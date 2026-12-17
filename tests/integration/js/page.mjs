import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';
const S = process.env.STATIC;
const state = JSON.parse(fs.readFileSync(process.env.STATE, 'utf8'));
state.files = { 'refs/x.md': { path: 'refs/x.md', filename: 'x.md', lines: 3, lang: 'markdown', lazy: true } };  // listed, text not sent
const asked = [];
const htmlText = fs.readFileSync(S + '/dashboard.html', 'utf8');
// load the components first, so the page finds window.blastUI when its script runs
globalThis.window = {};
await import(S + '/app/index.js');
const blastUI = globalThis.window.blastUI;
let last = null;
const realStream = blastUI.renderStream;
blastUI.renderStream = (c, p) => { last = { c, p }; realStream(c, p); };
const json = body => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
const page = htmlText.replace(/<script[\s\S]*?<\/script>/g, (m) => (/^<script>\s*\n\s*\/\/ Filled|JAVASCRIPT APPLICATION/.test(m) ? m : m)).trim();
const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');
const dom = new JSDOM(body, { url: 'http://localhost/?project=demo#t_plan', runScripts: 'dangerously', pretendToBeVisual: true,
  beforeParse(w) {
    globalThis.window = w; globalThis.document = w.document;
    for (const k of ['Node','Element','HTMLElement','Text','MouseEvent','Event']) globalThis[k] = w[k];
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
    w.Element.prototype.scrollTo = function () {}; w.Element.prototype.scrollIntoView = function () {};
    w.ResizeObserver = class { observe() {} disconnect() {} }; w.IntersectionObserver = class { observe() {} disconnect() {} };
    w.EventSource = class { constructor() {} close() {} };
    w.fetch = url => (asked.push(url), 0) || /api\/ref/.test(url) ? json({ path: 'refs/x.md', filename: 'x.md', content: '# Hello ref\n\nbody text', lines: 3, lang: 'markdown' })
      : /api\/projects/.test(url) ? json({ projects: [{ id: 'demo', name: 'demo' }] })
      : /api\/state/.test(url) ? json(state) : Promise.reject(new Error('unexpected fetch ' + url));
    w.console.error = (...a) => { console.error('[page error]', ...a); };
  } });
const w = dom.window;
// the classic script has run by now; the deferred modules add blastUI and the lib before DOMContentLoaded, as in a browser
w.blastUI = blastUI; Object.assign(w, blastUI.lib);
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setTimeout(r, 0)); };
await settle();
for (let i = 0; i < 100 && !last; i++) await new Promise(r => setTimeout(r, 20));  // the first load answers asynchronously
// inline handlers resolve names in this (Node) global scope; make the page's functions and vars visible there
for (const k of Object.getOwnPropertyNames(w)) if (!(k in globalThis) && ['function', 'object'].includes(typeof w[k])) globalThis[k] = w[k];

// text that depends on the clock, locale or time zone is not part of the structure
const DYNAMIC = /(^|\s)(msg-time|msg-reply-time|day-sep|ac-meta)(\s|$)/;
// Adjacent text nodes read as one (a component may draw "a b" as two nodes)
function kids(node, dyn) {
  const out = []; let text = null;
  for (const c of node.childNodes) {
    if (c.nodeType === 3) { text = (text ?? '') + c.data; continue; }
    if (text !== null) { out.push(dyn ? '"~"' : JSON.stringify(text)); text = null; }
    out.push(canon(c, dyn));
  }
  if (text !== null) out.push(dyn ? '"~"' : JSON.stringify(text));
  return out.join('');
}
function canon(node, dynamic = false) {
  if (node.nodeType === 3) return dynamic ? '"~"' : JSON.stringify(node.data);
  if (node.nodeType !== 1) return '';
  const dyn = dynamic || node.matches('.run-progress time') || DYNAMIC.test(node.getAttribute('class') || '') || node.hasAttribute('data-since') || node.hasAttribute('data-age');
  const attrs = [...node.attributes].filter(a => !a.name.startsWith('on') && !(['input','textarea'].includes(node.localName) && a.name === 'value') && !(dyn && a.name === 'title'))
    .map(a => `${a.name}=${JSON.stringify(a.name === 'style' ? a.value.replace(/;\s*$/, '') : a.value)}`).sort().join(' ');
  const extra = ['input','textarea'].includes(node.localName) ? ` .value=${JSON.stringify(node.value)}` : '';
  return `<${node.localName} ${attrs}${extra}>` + kids(node, dyn) + `</${node.localName}>`;
}
const thread = () => w.document.getElementById('view-thread');
// like assert.equal for two long strings, but says where they first differ
function same(a, b, msg) {
  if (a === b) return;
  let i = 0; while (i < a.length && a[i] === b[i]) i++;
  assert.fail(`${msg}\n  at ${i}\n  actual:   ...${a.slice(Math.max(0, i - 120), i + 160)}\n  expected: ...${b.slice(Math.max(0, i - 120), i + 160)}`);
}
const actual = () => [...thread().childNodes].map(n => canon(n)).join('');
// golden/thread-<task>.json holds the thread's markup as the string renderers made it; the page must still draw
// the same DOM from components. UPDATE_GOLDEN=1 rewrites them from the current blocks while all are markup, else
// from the drawn DOM (one entry per block): review the diff, it is the change to what the thread shows.
function expectedFromGolden(id, update = false) {
  const file = process.env.GOLDEN + `/thread-${id}.json`;
  if (update && process.env.UPDATE_GOLDEN) {
    const stream = thread().querySelector('.stream');
    const blocks = last.p.blocks.every(b => typeof b.html === 'string') ? last.p.blocks.map(b => b.html)
      : stream ? [...stream.children].map(c => c.outerHTML) : [];
    fs.writeFileSync(file, JSON.stringify(blocks, null, 1) + '\n');
  }
  const blocks = JSON.parse(fs.readFileSync(file, 'utf8'));
  const d = w.document.createElement('div');
  d.innerHTML = blocks.length ? '<div class="stream">' + blocks.join('') + '</div>' : last.p.emptyHtml;
  return [...d.childNodes].map(n => canon(n)).join('');
}
const mine = k => w[k];

// 1. the open task's thread is exactly what innerHTML would have drawn

assert.ok(last, 'the thread was rendered through the Stream');
const firstTask = w.eval('currentTaskId');
console.log('open task:', firstTask, '| blocks:', last.p.blocks.length);
assert.ok(last.p.blocks.length > 3);
same(actual(), expectedFromGolden(firstTask, true), 'thread DOM == golden (first task)');
const keys = last.p.blocks.map(b => b.key); assert.equal(new Set(keys).size, keys.length, 'block keys are unique');

// 2. the other task, then back
const other = state.tasks.map(t => t.id).find(id => id !== firstTask);
const blocksOf = {};
for (const id of [other, firstTask]) {
  w.selectTask(id); await settle();
  assert.equal(w.eval('currentTaskId'), id);
  same(actual(), expectedFromGolden(id, true), `thread DOM == golden (${id})`);
  blocksOf[id] = last.p.blocks.length;
  console.log(id, 'blocks', blocksOf[id], 'classes', [...new Set([...thread().querySelectorAll('[class]')].map(e => (e.getAttribute('class') || '').split(' ')[0]))].length);
}

// 3. a refresh with nothing new reuses every node
const before = [...thread().querySelectorAll('*')];
w.loadLiveState(); await settle();
const after = [...thread().querySelectorAll('*')];
assert.equal(after.length, before.length);
assert.ok(after.every((n, i) => n === before[i]), 'refresh keeps every DOM node');
same(actual(), expectedFromGolden(w.eval('currentTaskId')), 'after refresh');

// 4. opening a cut-off message sticks across a refresh
const msgs = [...thread().querySelectorAll('.msg')];
console.log('messages:', msgs.length, '| with a more-button:', thread().querySelectorAll('.msg-more').length);
const m = msgs[0]; const eid = m.dataset.eid;
m.querySelector('.msg-more') && (m.querySelector('.msg-more').dispatchEvent(new w.MouseEvent('click', { bubbles: true })));
if (m.querySelector('.msg-more')) {
  await settle();
  assert.equal(w.blastUI.store.expand.peek(eid), true); assert.ok(m.classList.contains('is-open'));
  w.loadLiveState(); await settle();
  assert.equal(thread().querySelector(`.msg[data-eid="${eid}"]`), m, 'same node'); assert.ok(m.classList.contains('is-open'), 'still open after refresh');
}

w.selectTask('t_plan'); await settle();
// 5. an open <details> follows streamState, and the page's ontoggle handler runs through the bridge
const spec = thread().querySelector('details.sb-spec');
if (spec) {
  spec.open = true; spec.dispatchEvent(new w.Event('toggle'));
  const k = 'spec:t_plan:chk';
  assert.equal(w.blastUI.store.expand.peek(k), true, 'ontoggle ran and the store holds it');
  w.loadLiveState(); await settle();
  assert.equal(thread().querySelector('details.sb-spec'), spec); assert.equal(spec.open, true);
}

// 6. an item that needs a person offers one link, not a card of buttons: Reply opens its thread with the cursor in the composer
{
  const you = thread().querySelector('.msg.st-you');
  assert.equal(you.querySelector('.msg-actions'), null, 'no Resolve / Reject on the timeline');
  assert.deepEqual([...you.querySelectorAll('.msg-tools button')].map((b) => b.dataset.act), ['quote', 'open'], 'and no second reply button');
  const k = you.dataset.eid.replace('item:', '');
  assert.equal(thread().querySelector('[data-act="ask-buddy"]'), null);
  you.querySelector('.msg-main').dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await settle();
  assert.equal(w.location.hash, '#t_plan', 'a click on the main thread picks the card, it opens nothing');
  you.querySelector('.msg-main').dispatchEvent(new w.MouseEvent('dblclick', { bubbles: true })); await settle();
  assert.equal(w.document.querySelector('#view-item [data-act="ask-buddy"]'), null);
  assert.ok(w.document.querySelector('#item-dock [data-recipient="buddy"]'));
  assert.equal(w.location.hash, '#t_plan/' + k, 'the item thread opens');
  assert.ok(w.document.querySelector('#item-dock textarea'), 'the thread docks its composer');
  w.closeItem(); await settle();
}

// 7. a listed file has no text until it is opened: the page asks /api/ref for it
assert.ok(!asked.some(u => /api\/ref/.test(u)), 'the state load does not fetch ref text');
{
  const audit = state.tasks.find(t => t.id === 't_plan').items.find(it => it.key === 'audit');
  const savedForm = audit.output_form;
  audit.output_form = { fields: [], values: { findings: { type: 'file', value: 'refs/x.md' } } };
  w.loadLiveState(); await settle();
  const link = thread().querySelector('[data-eid="item:audit"] [data-field="findings"] .file-link');
  assert.ok(link, 'the real stream context renders a findings file link');
  assert.ok(!asked.some(u => /api\/ref/.test(u)), 'rendering findings links does not fetch or inline file text');
  link.click(); await settle();
  audit.output_form = savedForm;
}
assert.ok(asked.some(u => /api\/ref\?.*key=refs%2Fx\.md/.test(u)), 'asked for the ref: ' + asked.join(' '));
assert.ok(w.document.getElementById('inspector-file-content').textContent.includes('Hello ref'), 'the ref is shown once it arrives');

// 7b. a live refresh while the file is open leaves the file itself alone (it used to flip the picker, the
// meta row and the text area hidden and shown on every refresh) and does not ask for the ref again
{
  const ids = ['inspector-picker', 'inspector-copy-btn', 'inspector-meta-row', 'inspector-scroll', 'inspector-file-content'];
  const seen = [];
  const mo = new w.MutationObserver(rs => rs.forEach(r => seen.push(r.type + ' ' + r.target.nodeName + '#' + (r.target.id || r.target.parentNode.id || r.target.parentNode.className) + ' ' + JSON.stringify(r.target.data || '').slice(0, 40) + ' ' + (r.attributeName || ''))));
  for (const id of ids) mo.observe(w.document.getElementById(id), id === 'inspector-picker' ? { attributes: true }  // its options are redrawn with the same text
    : { subtree: true, childList: true, characterData: true, attributes: true });
  const before = asked.splice(0);
  for (let i = 0; i < 3; i++) {
    const pf = w.eval('PROJECT_FILES["refs/x.md"]'); if (pf) pf.fetchedAt -= 5000;  // stale
    w.loadLiveState(); await settle();
  }
  await new Promise(r => setTimeout(r, 30));
  const again = asked.splice(0); asked.push(...before);
  assert.ok(!again.some(u => /api\/ref/.test(u)), 'a ref never changes: not fetched again on a refresh');
  assert.deepEqual(seen, [], 'a refresh does not touch the file view: ' + seen.join(' | '));
  mo.disconnect();
}

// 8. the page asks for the state with the project it already knows, in parallel with the project list
const early = asked.slice(0, 2).map(u => u.replace(/\?.*/, ''));
assert.deepEqual(early.sort(), ['/api/projects', '/api/state'], 'both requests start together: ' + asked.slice(0, 4).join(' '));
assert.equal(asked.filter(u => /api\/state/.test(u)).length >= 1, true);

// 9. replying to an item happens in its thread (the toolbar no longer carries "Reply in thread");
// the replies row opens the item and sending from its docked composer posts /api/items/reply
{
  w.selectTask('t_plan'); await settle();
  const posted = [];
  const realFetch = w.fetch;
  w.fetch = (url, opts) => /api\/items\/reply/.test(url) ? (posted.push([url, JSON.parse(opts.body)]), json({ ok: true })) : realFetch(url, opts);
  // the toolbar offers Copy session, never "Reply in thread": replies go through the thread link
  for (const e of thread().querySelectorAll('.msg-tools button')) assert.ok(!/Reply in thread/.test(e.textContent), 'no Reply-in-thread hover button');
  for (const e of thread().querySelectorAll('.msg')) assert.ok(!(e.querySelector(':scope > .msg-tools') && e.querySelector('.msg-actions')), 'an item with its own buttons has no hover bar');
  const you = thread().querySelector('.msg.st-you');
  const k = you.dataset.eid.replace('item:', '');
  you.querySelector('.msg-tools [data-act="open"]').dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await settle();
  assert.equal(w.location.hash.split('?')[0], '#t_plan/' + k, 'the thread link opens the item');
  const box = w.document.querySelector('#item-dock textarea');
  assert.ok(box, 'the thread docks a composer');
  box.value = 'also check the edge case'; box.dispatchEvent(new w.Event('input', { bubbles: true })); await settle();
  w.document.querySelector('#item-dock [data-act="reply"]').dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await settle();
  assert.equal(posted.length, 1, 'one request');
  assert.ok(/api\/items\/reply$/.test(posted[0][0]));
  assert.equal(posted[0][1].item, k); assert.equal(posted[0][1].summary, 'also check the edge case');
  w.fetch = realFetch;
  w.closeItem(); await settle();
}

{
  // 10. task brief renders rich Markdown and folds long goals with a persisted toggle
  w.selectTask('t_plan'); await settle();
  const goalEl = w.document.getElementById('task-brief-text');
  const toggleBtn = w.document.getElementById('task-brief-goal-toggle');
  assert.ok(goalEl.querySelector('.rich p'), 'short task goal renders via renderRich');
  assert.ok(toggleBtn.classList.contains('hidden'), 'short task goal has no fold toggle');
  const tPlan = state.tasks.find(t => t.id === 't_plan');
  const origGoal = tPlan.goal;
  tPlan.goal = 'Fix `add()` perf:\n\n- ' + 'a'.repeat(220) + '\n- ' + 'b'.repeat(220);
  w.renderTaskHeader(); await settle();
  assert.equal(goalEl.querySelector('code').textContent, 'add()', 'inline code renders in task goal');
  assert.equal(goalEl.querySelectorAll('li').length, 2, 'markdown list renders in task goal');
  assert.ok(!toggleBtn.classList.contains('hidden') && goalEl.classList.contains('is-folded'), 'long goal folds by default');
  toggleBtn.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await settle();
  assert.ok(!goalEl.classList.contains('is-folded') && w.blastUI.store.expand.peek('goal:t_plan') === true, 'toggle expands and persists');
  tPlan.goal = origGoal;
  w.renderTaskHeader(); await settle();
}

{
  const key = k => w.document.dispatchEvent(new w.KeyboardEvent('keydown', { key: k, bubbles: true }));
  const sb = () => w.document.getElementById('left-sidebar').style.marginLeft !== '';
  const before = sb(); key('['); assert.equal(before, false); assert.equal(sb(), true, '[ folds the sidebar away');
  const ins = () => w.eval('rightInspectorOpen'); const b2 = ins(); key(']'); assert.equal(b2, true); assert.equal(ins(), false, '] closes the file panel');
}
{
  // 11. a question in a thread is an icon on the root card; clicking it opens the parent's thread and flashes the card
  const tPlan = state.tasks.find(t => t.id === 't_plan');
  tPlan.items.push({ key: 'audit/ask', title: 'Which port?', role: 'human', state: 'waiting', stored: 'open', waits_for: 'answer', parent: 'audit', by: 'audit', after: [] });
  w.loadLiveState(); await settle();
  w.selectTask('t_plan'); await settle();
  const icon = thread().querySelector('[data-eid="item:audit"] [data-ask="audit/ask"].is-open');
  assert.ok(icon, 'the root card shows the open question');
  icon.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await settle();
  await new Promise(r => setTimeout(r, 60));  // the hash change, then the next frame
  assert.equal(w.location.hash.split('?')[0], '#t_plan/audit');
  assert.ok(w.document.querySelector('#view-item [data-child="audit/ask"]').classList.contains('flash'), 'the question card is flashed');
  w.closeItem(); await settle();
  tPlan.items.pop();
}
{
  // 12. the composer of a root's page replies to the root; a step card's Reply retargets it until sent or ×
  const tPlan = state.tasks.find(t => t.id === 't_plan');
  tPlan.items.push({ key: 'audit/review', title: 'Review the audit', role: 'reviewer', state: 'waiting', stored: 'open', parent: 'audit', by: 'audit', after: [] });
  tPlan.items.push({ key: 'audit/port', title: 'Which port?', role: 'human', state: 'waiting', stored: 'open', waits_for: 'answer', parent: 'audit', by: 'audit', after: [],
    form: { fields: [{ name: 'answer', type: 'choice', options: ['yes', 'no'], fill: 'person', required: true }], values: {} } });
  const posted = [];
  const realFetch = w.fetch;
  w.fetch = (url, opts) => /api\/items\/(reply|retry-comment)/.test(url) ? (posted.push(JSON.parse(opts.body)), json({ ok: true })) : realFetch(url, opts);
  w.loadLiveState(); await settle();
  w.selectTask('t_plan'); await settle();
  w.openItem('audit'); await settle(); await new Promise(r => setTimeout(r, 60));
  const dock = () => w.document.getElementById('item-dock');
  const target = () => dock().querySelector('[data-target]');
  const press = async el => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await settle(); };
  const send = async text => {
    const box = dock().querySelector('textarea');
    box.value = text; box.dispatchEvent(new w.Event('input', { bubbles: true })); await settle();
    await press(dock().querySelector('[data-act="reply"]'));
  };
  const cardReply = k => w.document.querySelector('#view-item [data-child="' + k + '"] [data-act="reply-to"]');
  assert.equal(target(), null);
  // a branch has no default addressee: the reply waits until @ or a card's Reply picks one
  await send('to nobody');
  assert.equal(posted.length, 0);
  assert.match(dock().querySelector('.cmp-err').textContent, /用 @ 选择/);
  await press(cardReply('audit/review'));
  assert.equal(target().dataset.target, 'audit/review');
  assert.match(target().textContent, /@reviewer · audit\/review/);
  assert.equal(dock().querySelector('.cmp').dataset.draft, 't_plan:audit/review');
  assert.equal(w.document.activeElement, dock().querySelector('textarea'));
  await send('to the step');
  assert.equal(posted.at(-1).item, 'audit/review');
  assert.equal(target(), null, 'sent: no addressee again');
  assert.equal(dock().querySelector('.cmp').dataset.draft, 't_plan:branch:audit');
  await press(cardReply('audit/review'));
  await press(target().querySelector('.cmp-x'));
  assert.equal(target(), null, '× clears the addressee');
  // [Discuss] on a step's question card folds that card and targets it
  await press(w.document.querySelector('#view-item [data-child="audit/port"] .qc-discuss'));
  assert.equal(target().dataset.target, 'audit/port');
  assert.equal(w.document.querySelector('#view-item [data-child="audit/port"] .qc'), null);
  await send('why that port?');
  assert.equal(posted.at(-1).item, 'audit/port');
  await w.eval('ITEM_CTX').retryComment('audit/port'); await settle();
  assert.equal(posted.at(-1).item, 'audit/port', 'retry goes to the card\'s item');
  w.blastUI.store.expand.delete('discuss:t_plan:audit/port');
  // Reply in thread from the timeline (focus) targets the step it names
  w.closeItem(); await settle();
  w.openItem('audit/review', { focus: true }); await settle();
  assert.equal(w.location.hash.split('?')[0], '#t_plan/audit');
  assert.equal(target().dataset.target, 'audit/review');
  w.openItem('audit', { focus: true }); await settle();
  assert.equal(target().dataset.target, 'audit', 'naming the root picks it as the addressee');
  w.fetch = realFetch;
  w.closeItem(); await settle();
  tPlan.items.splice(-2);
}
{
  // 13. clicking a card picks it for the right panel; a control inside it does not; clicking again returns to the root
  const tPlan = state.tasks.find(t => t.id === 't_plan');
  tPlan.items.push({ key: 'audit/ask', title: 'Which port?', role: 'human', state: 'done', stored: 'done', parent: 'audit', by: 'audit', after: [] });
  w.loadLiveState(); await settle();
  w.selectTask('t_plan'); await settle();
  w.openItem('audit'); await settle(); await new Promise(r => setTimeout(r, 60));
  const card = () => w.document.querySelector('#view-item [data-child="audit/ask"]');
  const press = async el => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); await settle(); };
  const row = () => w.document.querySelector('#right-timeline .rt-row.is-open')?.dataset.key;
  w.eval("rightTab = 'timeline'; renderActiveView()"); await settle();
  assert.equal(row(), 'audit');
  await press(card().querySelector('[data-act="reply-to"]') || w.document.querySelector('#item-dock textarea'));
  assert.equal(card().dataset.selected, undefined);
  await press(card().querySelector('.msg-head'));
  assert.equal(card().dataset.selected, 'true');
  assert.equal(row(), 'audit/ask', 'the timeline highlights the picked step');
  await press(card().querySelector('.msg-head'));
  assert.equal(card().dataset.selected, undefined);
  assert.equal(row(), 'audit');
  w.closeItem(); await settle();
  tPlan.items.pop();
}
{
  // A branch decision is already a chronological routing card in its subthread.
  const plan = state.tasks.find(t => t.id === 't_plan');
  const key = 'planner@local';
  const entries = plan.turns.at(-1).entries;
  plan.items.push({ key, role: 'planner', state: 'done', headline: 'Unblock the task: audit',
    added_id: 't1.81', why: { kind: 'stuck', blocked: [{ key: 'audit' }] }, transfer: { scopes: ['audit'] } });
  entries.push({ id: 't1.81', kind: 'msg', action: 'ITEM', key, timestamp: 1760000800 },
    { id: 't1.82', kind: 'msg', action: 'REPORT', item: key, timestamp: 1760000801,
      retry: ['audit'], summary: { title: 'Retry only the audit' } });
  w.loadLiveState(); await settle();
  w.selectTask('t_plan'); await settle();
  const activity = thread().querySelector('.activity-entry .is-activity');
  assert.ok(activity);
  assert.equal(thread().querySelector('[data-eid="item:planner@init"], [data-act=topic-reply]'), null);
  activity.dispatchEvent(new w.MouseEvent('dblclick', { bubbles: true })); await settle();
  assert.equal(w.eval('currentItemKey'), null);
  w.openItem('planner@init'); await settle();
  assert.equal(w.eval('currentItemKey'), null);
  assert.doesNotMatch(thread().textContent, /Retry only the audit/);
  w.openItem('audit'); await settle();
  const view = w.document.querySelector('#view-item .th-view');
  assert.match(view.querySelector('[data-card="planner@local:routing"]').textContent, /Retry only the audit/);
  assert.equal(view.textContent.split('Retry only the audit').length, 2);
  w.closeItem(); await settle();
  plan.items.pop();
  entries.splice(-2);
}
{
  // The phone composer opens explicitly and keeps its draft while collapsed.
  w.innerWidth = 390;
  w.syncPhonePage();
  w.openItem('audit'); await settle();
  const dock = w.document.getElementById('item-dock');
  const toggle = w.document.getElementById('phone-composer-toggle');
  const box = () => dock.querySelector('textarea');
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(w.getComputedStyle(dock).display, 'none');
  toggle.click();
  assert.equal(toggle.getAttribute('aria-expanded'), 'true');
  assert.equal(w.document.activeElement, box());
  box().value = 'Still writing';
  box().dispatchEvent(new w.Event('input', { bubbles: true }));
  await settle();
  toggle.click();
  assert.equal(w.getComputedStyle(dock).display, 'none');
  toggle.click();
  assert.equal(box().value, 'Still writing');
  toggle.click();
  w.openItem('audit', { focus: true }); await settle();
  assert.equal(toggle.getAttribute('aria-expanded'), 'true');
  assert.equal(w.document.activeElement, box());
  w.closeItem(); await settle();
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
}
console.log('PAGE OK'); process.exit(0);
