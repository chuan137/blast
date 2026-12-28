// The candidate audit panel (Settings > Long-term memory > Memory candidates), in a real DOM.
// Drawn through the settings page, where it sits next to MemoryPanel. The fake fetcher answers the
// staging API of docs/design/extract-pipeline.md ("A person's review"); every request is recorded.
// Locators the panel must provide (the test's contract, not the design's):
//   section[aria-label="Memory candidates"]  the panel; its rows are li or tr elements
//   filter buttons whose text starts with the status and ends with the count, e.g. "pending (3)"
//   a row's expand toggle is the one button with aria-expanded; its other buttons are the actions
//   form fields are labelled (aria-label or <label>) "Summary", "Category", "Index line", "Reason", "Task"
import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = dom.window[k];
await import(process.env.STATIC + '/app/index.js');
const ui = globalThis.window.blastUI;
assert.ok(ui && ui.renderSettings, 'blastUI.renderSettings is registered');

const settle = async (ms = 200) => {
  await new Promise(r => setTimeout(r, ms));
  for (let i = 0; i < 6; i++) await new Promise(r => setTimeout(r, 0));
};
const text = el => (el?.textContent ?? '').replace(/\s+/g, ' ').trim();
const STATUSES = ['pending', 'held', 'promoted', 'merged', 'dropped'];

// ---- fake server -------------------------------------------------------------------------------
let db;
let calls = [];
const force = { list: null, promote: null, drop: null, item: null }; // list: every time; the rest: once
const gates = {};
function gate(key) {
  let open;
  const promise = new Promise(r => { open = r; });
  gates[key] = { promise };
  return () => open();
}
async function hold(key) {
  const g = gates[key];
  if (!g) return;
  delete gates[key];
  await g.promise;
}
const ok = body => ({ ok: true, status: 200, json: async () => structuredClone(body) });
const fail = (status, error) => ({ ok: false, status, json: async () => ({ error }) });

function reset() {
  calls = [];
  for (const k of Object.keys(gates)) delete gates[k];
  force.list = null; force.promote = null; force.drop = null; force.item = null;
  // The task lives in source.task, as staging_candidate (blast/pipeline/stages.py) stores it; there is no top-level task.
  const cand = (id, o) => {
    const { task = 't5', ...rest } = o;
    return {
      id, project: 'demo', status: 'pending', category: 'observation', summary: id, reason: '',
      created: 1000, ended: 1000, proposed_supersedes: [], tags: [],
      excerpt: { user: '', transcript: '' }, source: { turn_id: 'turn-' + id, repo: 'demo', commit: 'abc1234', task },
      ...rest,
    };
  };
  db = {
    candidates: [
      cand('c_alpha1', {
        summary: 'Redis must run on port 6380', category: 'constraint', reason: 'Stated by the user in the turn',
        proposed_supersedes: ['m_old1'],
        excerpt: { user: 'use port 6380 for redis', transcript: 'redis runs on port 6380' },
      }),
      cand('c_beta2', { summary: 'Local ffmpeg is version 6.1', task: 't6', status: 'held', reason: 'Depends on this machine' }),
      cand('c_gamma3', { summary: 'The docs say retries are three', status: 'dropped', reason: 'documented' }),
      cand('c_delta4', { summary: 'Promoted fact about caches', task: 't6', status: 'promoted' }),
      cand('c_eps5', { summary: 'Merged fact about logs', status: 'merged' }),
      cand('c_plain', { summary: 'Plain pending fact', task: 't7' }),
      cand('c_html', {
        summary: '<img src=x onerror="window.__xss=1"><b>Bold</b> fact', task: 't8',
        excerpt: { user: '<script>window.__xss2 = 1</script>', transcript: '' },
      }),
      cand('o_1', { project: 'other', summary: 'Other project fact', task: 't1' }),
    ],
    audits: {
      c_alpha1: [{ run_id: 'a_1', ts: 1001, state: 'planned', trigger: 'manual', decision: {
        action: 'promote', category: 'constraint', summary: 'Model summary: Redis port is 6380',
        index_line: '- Redis port 6380 (c_alpha1)', reason: 'Needed later', reason_code: null,
        evidence: [{ kind: 'turn', ref: 'turn', quote: 'user confirmed the port' }] } }],
      c_beta2: [{ run_id: 'a_2', ts: 1002, state: 'applied', trigger: 'manual', decision: {
        action: 'hold', reason_code: 'local_environment', reason: 'Depends on this machine',
        evidence: [{ kind: 'turn', ref: 'turn', quote: 'ffmpeg 6.1 here' }] } }],
      c_gamma3: [
        { run_id: 'a_3', ts: 1003, state: 'applied', trigger: 'manual', decision: {
          action: 'drop', reason_code: 'documented', reason: 'The README already says it',
          evidence: [{ kind: 'doc', ref: 'docs/README.md:1', quote: 'retries are three' }] } },
        { run_id: 'a_4', ts: 1004, state: 'error', trigger: 'manual', error: 'model timed out' },
      ],
    },
    memories: {
      demo: [{ id: 'm_old1', summary: 'Old port note', category: 'constraint', timestamp: 900, tags: [], stale: null }],
      other: [], empty: [],
    },
  };
}

const listBody = (project, status, task) => {
  const inTask = db.candidates.filter(x => x.project === project && (!task || x.source?.task === task));
  const counts = { all: inTask.length };
  for (const s of STATUSES) counts[s] = inTask.filter(x => x.status === s).length;
  const rows = inTask.filter(x => status === 'all' || x.status === status);
  return { project, counts, candidates: rows.map(({ excerpt, ...r }) => r) };
};

async function fetcher(url, opts) {
  const u = new URL(url, 'http://localhost');
  const method = opts?.method || 'GET';
  const body = opts?.body ? JSON.parse(opts.body) : undefined;
  const project = u.searchParams.get('project');
  const id = u.searchParams.get('id');
  calls.push({ method, path: u.pathname, project, status: u.searchParams.get('status'), task: u.searchParams.get('task'), id, body });
  const find = () => db.candidates.find(x => x.id === body?.id && x.project === project);

  if (u.pathname === '/api/memories/staging' && method === 'GET') {
    const status = u.searchParams.get('status') || 'all';
    const task = u.searchParams.get('task') || '';
    await hold(`list|${project}|${status}|${task}`);
    if (force.list) return fail(force.list.status, force.list.error);
    return ok(listBody(project, status, task));
  }
  if (u.pathname === '/api/memories/staging/item' && method === 'GET') {
    await hold(`item|${id}`);
    if (force.item) { const f = force.item; force.item = null; return fail(f.status, f.error); }
    const cand = db.candidates.find(x => x.id === id && x.project === project);
    if (!cand) return fail(404, 'No such candidate');
    return ok({ candidate: cand, audits: db.audits[id] || [] });
  }
  if (u.pathname === '/api/memories/staging/promote' && method === 'POST') {
    await hold('promote');
    const cand = find();
    if (!cand) return fail(404, 'No such candidate');
    const f = force.promote;
    if (f) { force.promote = null; f.then?.(); return fail(f.status, f.error); }
    if (body.status !== cand.status) return fail(409, 'Candidate is ' + cand.status + ' now');
    cand.status = 'promoted';
    db.memories[project].push({ id: cand.id, summary: body.summary, category: body.category, tags: [], timestamp: 1100, stale: null });
    return ok({ id: cand.id, status: 'promoted' });
  }
  if (u.pathname === '/api/memories/staging/drop' && method === 'POST') {
    await hold('drop');
    const cand = find();
    if (!cand) return fail(404, 'No such candidate');
    const f = force.drop;
    if (f) { force.drop = null; return fail(f.status, f.error); }
    if (body.status !== cand.status) return fail(409, 'Candidate is ' + cand.status + ' now');
    cand.status = 'dropped';
    cand.reason = body.reason;
    return ok({ id: cand.id, status: 'dropped' });
  }
  if (u.pathname === '/api/memories' && method === 'GET') {
    return ok({ memories: db.memories[project] || [] });
  }
  return fail(404, 'not found');  // the project settings tab's reads: not what these tests cover
}

// ---- drawing and finding -----------------------------------------------------------------------
let c, box;
async function mount(project = 'demo') {
  box?.remove();
  box = document.createElement('div');
  document.body.append(box);
  c = box;
  ui.renderSettings(c, { project, fetcher, registerSettingsSave: () => {} });
  await settle();
  c.querySelector('[data-tab="memory"]').click();
  await settle();
}
const need = (el, what) => { assert.ok(el, 'missing: ' + what); return el; };
const P = () => need(c.querySelector('section[aria-label="Memory candidates"]'), 'the Memory candidates panel');
const rowOf = summary => [...P().querySelectorAll('li, tr')].find(el => text(el).includes(summary));
const toggleOf = row => need(need(row, 'a candidate row').querySelector('button[aria-expanded]'), 'the row expand toggle');
const actionsOf = row => [...need(row, 'a candidate row').querySelectorAll('button')].filter(b => !b.hasAttribute('aria-expanded'));
const buttonIn = (scope, re) => need([...need(scope, 'a candidate row').querySelectorAll('button')].find(b => re.test(text(b))), 'button ' + re);
const filterBtn = label => [...P().querySelectorAll('button')]
  .find(b => new RegExp('^' + label + '\\b', 'i').test(text(b)) && !b.closest('li, tr'));
const labelOf = el => el.getAttribute('aria-label')
  || (el.id && el.ownerDocument.querySelector(`label[for="${el.id}"]`)?.textContent) || el.closest('label')?.textContent || '';
const fieldIn = (scope, re) => [...need(scope, 'a candidate row').querySelectorAll('input, textarea, select')].find(el => re.test(labelOf(el)));
const taskControl = () => need([...P().querySelectorAll('select, input')].find(el => /task/i.test(labelOf(el))), 'a task filter control');
const setValue = (el, value) => {
  need(el, 'a form field');
  el.value = value;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
};
const reqs = (method, path) => calls.filter(x => x.method === method && x.path === path);
const listReqs = () => reqs('GET', '/api/memories/staging');
const itemReqs = () => reqs('GET', '/api/memories/staging/item');
const alertIn = scope => need(scope, 'the panel').querySelector('[role="alert"]');
const expand = async summary => { toggleOf(rowOf(summary)).click(); await settle(); };

// ---- the cases ---------------------------------------------------------------------------------
const cases = [];
const it = (name, fn) => cases.push({ name, fn });

it('opens on the memory tab and asks for the pending candidates once, with counts', async () => {
  reset();
  await mount('demo');
  await settle(300);
  assert.equal(listReqs().length, 1, 'one list request, no loop');
  assert.equal(listReqs()[0].status, 'pending', 'default filter is pending');
  for (const [label, n] of [['pending', 3], ['held', 1], ['promoted', 1], ['merged', 1], ['dropped', 1], ['all', 7]]) {
    const b = filterBtn(label);
    assert.ok(b, label + ' filter button');
    assert.match(text(b), new RegExp('\\b' + n + '\\b'), label + ' shows its count');
  }
  assert.equal(filterBtn('pending').getAttribute('aria-pressed'), 'true');
  assert.ok(rowOf('Redis must run on port 6380'), 'a pending row is listed');
  assert.equal(rowOf('Local ffmpeg is version 6.1'), undefined, 'a held row is not listed under pending');
});

it('filters by status and by task, and asks the server for each filter', async () => {
  reset();
  await mount('demo');
  need(filterBtn('held'), 'filter button held').click();
  await settle();
  assert.equal(listReqs().at(-1).status, 'held');
  assert.ok(rowOf('Local ffmpeg is version 6.1'), 'held rows after the held filter');
  assert.equal(rowOf('Redis must run on port 6380'), undefined);
  need(filterBtn('pending'), 'filter button pending').click();
  await settle();
  taskControl();
  setValue(taskControl(), 't5');
  await settle();
  const last = listReqs().at(-1);
  assert.equal(last.task, 't5', 'the task filter is sent');
  assert.equal(last.status, 'pending', 'the status filter stays with it');
  assert.ok(rowOf('Redis must run on port 6380'));
  assert.equal(rowOf('Plain pending fact'), undefined, 'a pending row of another task is hidden');
});

it('shows the row fields, and says what empty, loading and failed look like', async () => {
  reset();
  await mount('demo');
  const row = rowOf('Redis must run on port 6380');
  for (const piece of ['constraint', 'pending', 't5', 'Stated by the user in the turn']) {
    assert.ok(text(row).includes(piece), 'row shows ' + piece);
  }

  reset();
  await mount('empty');
  assert.match(text(P()), /no (memory )?candidates/i, 'an empty list says so');
  assert.equal(P().querySelectorAll('li, tr').length, 0);
  assert.equal(alertIn(P()), null);

  reset();
  const release = gate('list|demo|pending|');
  await mount('demo');
  assert.match(text(P()), /loading/i, 'loading is shown while the list is out');
  release();
  await settle();
  assert.doesNotMatch(text(P()), /loading/i);
  assert.ok(rowOf('Redis must run on port 6380'));

  reset();
  force.list = { status: 500, error: 'Staging list failed' };
  await mount('demo');
  assert.ok(alertIn(P()), 'a failed list uses role="alert"');
  assert.match(alertIn(P()).textContent, /Staging list failed/);
  force.list = null;
});

it('loads a candidate only when its row is expanded, then shows excerpt, source, supersede hint and audit', async () => {
  reset();
  await mount('demo');
  need(filterBtn('all'), 'filter button all').click();
  await settle();
  assert.equal(itemReqs().length, 0, 'no detail request before expanding');

  await expand('Redis must run on port 6380');
  assert.equal(itemReqs().length, 1, 'one detail request on expand');
  assert.equal(itemReqs()[0].id, 'c_alpha1');
  let row = rowOf('Redis must run on port 6380');
  for (const piece of ['use port 6380 for redis', 'turn-c_alpha1', 'm_old1', 'Model summary', 'Needed later', 'user confirmed the port']) {
    assert.ok(text(row).includes(piece), 'expanded row shows ' + piece);
  }
  assert.match(text(row), /supersede/i, 'the supersede hint is named');

  await expand('The docs say retries are three');
  row = rowOf('The docs say retries are three');
  for (const piece of ['documented', 'The README already says it', 'docs/README.md:1', 'retries are three', 'model timed out', 'drop']) {
    assert.ok(text(row).includes(piece), 'audit shows ' + piece);
  }

  await expand('Plain pending fact');
  assert.match(text(rowOf('Plain pending fact')), /no audit record/i, 'no audit record is said out loud');
});

it('Promote opens a form prefilled from the model, cancels without a request, and posts after the second click', async () => {
  reset();
  await mount('demo');
  need(filterBtn('all'), 'filter button all').click();
  await settle();

  buttonIn(rowOf('Redis must run on port 6380'), /^promote$/i).click();
  await settle();
  let row = rowOf('Redis must run on port 6380');
  assert.equal(fieldIn(row, /summary/i)?.value, 'Model summary: Redis port is 6380', 'summary prefilled from the model');
  assert.equal(fieldIn(row, /category/i)?.value, 'constraint', 'category prefilled from the model');
  assert.equal(fieldIn(row, /index/i)?.value, '- Redis port 6380 (c_alpha1)', 'index line prefilled from the model');
  assert.equal(reqs('POST', '/api/memories/staging/promote').length, 0, 'opening the form sends nothing');

  setValue(fieldIn(row, /summary/i), 'Discarded edit');
  buttonIn(row, /^cancel$/i).click();
  await settle();
  assert.equal(reqs('POST', '/api/memories/staging/promote').length, 0, 'Cancel sends nothing');
  assert.equal(fieldIn(rowOf('Redis must run on port 6380'), /summary/i), undefined, 'Cancel closes the form');

  buttonIn(rowOf('Redis must run on port 6380'), /^promote$/i).click();
  await settle();
  row = rowOf('Redis must run on port 6380');
  setValue(fieldIn(row, /summary/i), 'Redis port is 6380, edited');
  buttonIn(row, /^confirm/i).click();
  await settle();
  const posts = reqs('POST', '/api/memories/staging/promote');
  assert.equal(posts.length, 1, 'one POST after the second click');
  assert.equal(posts[0].body.id, 'c_alpha1');
  assert.equal(posts[0].body.status, 'pending', 'the body carries the status the person saw');
  assert.equal(posts[0].body.summary, 'Redis port is 6380, edited');
  assert.equal(posts[0].body.category, 'constraint');
  assert.equal(posts[0].body.index_line, '- Redis port 6380 (c_alpha1)');

  reset();
  await mount('demo');
  buttonIn(rowOf('Plain pending fact'), /^promote$/i).click();
  await settle();
  row = rowOf('Plain pending fact');
  assert.equal(fieldIn(row, /summary/i)?.value, 'Plain pending fact', 'no model value: summary is the candidate text');
  assert.equal(fieldIn(row, /category/i)?.value, 'observation', 'no model value: category is the candidate own');
  assert.equal(fieldIn(row, /index/i)?.value, 'Plain pending fact', 'no model value: index line is the candidate text');
});

it('Drop needs a reason, and only the second click posts', async () => {
  reset();
  await mount('demo');
  buttonIn(rowOf('Redis must run on port 6380'), /^drop$/i).click();
  await settle();
  let row = rowOf('Redis must run on port 6380');
  assert.equal(reqs('POST', '/api/memories/staging/drop').length, 0, 'the first click sends nothing');
  assert.equal(fieldIn(row, /reason/i)?.value ?? '', '', 'a reason field is open and empty');
  buttonIn(row, /^confirm/i)?.click();
  await settle();
  assert.equal(reqs('POST', '/api/memories/staging/drop').length, 0, 'an empty reason sends nothing');

  setValue(fieldIn(rowOf('Redis must run on port 6380'), /reason/i), 'Duplicate of an older note');
  buttonIn(rowOf('Redis must run on port 6380'), /^confirm/i).click();
  await settle();
  const posts = reqs('POST', '/api/memories/staging/drop');
  assert.equal(posts.length, 1, 'one POST after the reason and the second click');
  assert.equal(posts[0].body.id, 'c_alpha1');
  assert.equal(posts[0].body.status, 'pending');
  assert.equal(posts[0].body.reason, 'Duplicate of an older note');
});

it('shows Promote and Drop by status: none for promoted and merged, Promote only for dropped, both for pending and held', async () => {
  reset();
  await mount('demo');
  need(filterBtn('all'), 'filter button all').click();
  await settle();
  const names = summary => actionsOf(rowOf(summary)).map(b => text(b));
  assert.deepEqual(names('Promoted fact about caches'), [], 'promoted: no action buttons');
  assert.deepEqual(names('Merged fact about logs'), [], 'merged: no action buttons');
  const dropped = names('The docs say retries are three');
  assert.equal(dropped.length, 1, 'dropped: one action button');
  assert.match(dropped[0], /promote/i, 'dropped: that button is Promote');
  for (const summary of ['Redis must run on port 6380', 'Local ffmpeg is version 6.1']) {
    const got = names(summary);
    assert.ok(got.some(n => /promote/i.test(n)), summary + ': Promote');
    assert.ok(got.some(n => /drop/i.test(n)), summary + ': Drop');
  }
});

it('disables the row while a request runs, sends one POST for a double click, then refreshes the lists', async () => {
  reset();
  await mount('demo');
  buttonIn(rowOf('Plain pending fact'), /^promote$/i).click();
  await settle();
  const release = gate('promote');
  const memoryBefore = reqs('GET', '/api/memories').length;
  const listBefore = listReqs().length;
  const first = buttonIn(rowOf('Plain pending fact'), /^confirm/i);
  first.click();
  buttonIn(rowOf('Plain pending fact'), /^confirm/i)?.click();
  first.click();
  await settle();
  const busy = actionsOf(rowOf('Plain pending fact'));
  assert.ok(busy.length > 0, 'the row keeps its buttons while busy');
  assert.ok(busy.every(b => b.disabled), 'every action is disabled while the request runs');
  assert.equal(reqs('POST', '/api/memories/staging/promote').length, 1, 'a double click sends one POST');

  release();
  await settle();
  assert.equal(rowOf('Plain pending fact'), undefined, 'the promoted row leaves the pending list');
  assert.ok(listReqs().length > listBefore, 'the candidate list is read again');
  assert.ok(reqs('GET', '/api/memories').length > memoryBefore, 'MemoryPanel is read again');
  const memory = c.querySelector('section[aria-label="Long-term memory"]');
  assert.ok(text(memory).includes('Plain pending fact'), 'MemoryPanel lists the new memory');
  assert.match(text(filterBtn('pending')), /\b2\b/, 'pending count drops');
  assert.match(text(filterBtn('promoted')), /\b2\b/, 'promoted count rises');
});

it('keeps what the person typed on 409, 400 and 503, and shows the server text', async () => {
  for (const [status, error] of [[409, 'Candidate is dropped now'], [400, 'Summary is required'], [503, 'No working embedder']]) {
    reset();
    await mount('demo');
    need(filterBtn('all'), 'filter button all').click();
    await settle();
    buttonIn(rowOf('Redis must run on port 6380'), /^promote$/i).click();
    await settle();
    setValue(fieldIn(rowOf('Redis must run on port 6380'), /summary/i), 'Typed by me');
    force.promote = { status, error, then: status === 409 ? () => { db.candidates[0].status = 'dropped'; } : undefined };
    const listBefore = listReqs().length;
    buttonIn(rowOf('Redis must run on port 6380'), /^confirm/i).click();
    await settle();
    assert.ok(alertIn(P()), status + ': an alert is shown');
    assert.ok(alertIn(P()).textContent.includes(error), status + ': the server text is shown');
    assert.equal(fieldIn(rowOf('Redis must run on port 6380'), /summary/i)?.value, 'Typed by me', status + ': the typed text is kept');
    if (status === 409) {
      assert.ok(listReqs().length > listBefore, '409 reads the candidate list again');
      assert.match(text(rowOf('Redis must run on port 6380')), /dropped/i, '409 shows the new status');
    }
    force.promote = null;
  }
});

it('ignores a late answer for an old filter or an old project', async () => {
  reset();
  await mount('demo');
  const release = gate('list|demo|held|');
  need(filterBtn('held'), 'filter button held').click();
  await settle();
  need(filterBtn('dropped'), 'filter button dropped').click();
  await settle();
  assert.ok(rowOf('The docs say retries are three'), 'dropped rows show');
  release();
  await settle();
  assert.equal(rowOf('Local ffmpeg is version 6.1'), undefined, 'the late held answer does not replace the dropped list');
  assert.ok(rowOf('The docs say retries are three'));
  assert.equal(filterBtn('dropped').getAttribute('aria-pressed'), 'true');

  reset();
  const releaseDemo = gate('list|demo|pending|');
  await mount('demo');
  await mount('other');
  releaseDemo();
  await settle();
  assert.ok(rowOf('Other project fact'), 'the other project shows its rows');
  assert.equal(rowOf('Redis must run on port 6380'), undefined, 'the late demo answer does not replace them');
});

it('draws candidate text as text, never as HTML', async () => {
  reset();
  await mount('demo');
  const summary = '<img src=x onerror="window.__xss=1"><b>Bold</b> fact';
  assert.ok(rowOf(summary), 'the row shows the summary text');
  assert.equal(P().querySelector('img, b'), null, 'no element is made from the summary');
  assert.ok(text(P()).includes('<b>Bold</b> fact'), 'the literal text is shown');
  assert.equal(window.__xss, undefined);
  await expand(summary);
  assert.equal(P().querySelector('script'), null, 'no script element from the excerpt');
  assert.ok(text(rowOf(summary)).includes('<script>window.__xss2 = 1</script>'), 'the excerpt is shown as text');
  assert.equal(window.__xss2, undefined);
});

// ---- a 409 that means someone else changed the candidate ---------------------------------------
const REDIS = 'Redis must run on port 6380';
const setCandidate = (id, status) => { db.candidates.find(x => x.id === id).status = status; };
const confirmOf = summary => buttonIn(rowOf(summary), /^confirm/i);
const cancelOf = summary => buttonIn(rowOf(summary), /^cancel$/i);
const openAllFilter = async () => { need(filterBtn('all'), 'filter button all').click(); await settle(); };
const openForm = async (summary, action) => {
  buttonIn(rowOf(summary), new RegExp('^' + action + '$', 'i')).click();
  await settle();
};
const promotePosts = () => reqs('POST', '/api/memories/staging/promote');
const dropPosts = () => reqs('POST', '/api/memories/staging/drop');

it('409 that changed the status: Confirm is disabled, a second click sends nothing, the new status and typed text stay, and the row says to reopen', async () => {
  reset();
  await mount('demo');
  await openAllFilter();
  await openForm(REDIS, 'promote');
  setValue(fieldIn(rowOf(REDIS), /summary/i), 'Typed before the change');
  setCandidate('c_alpha1', 'dropped'); // someone else drops it while the form is open
  confirmOf(REDIS).click();
  await settle();
  assert.equal(promotePosts().length, 1, 'the first Confirm sends one POST');
  assert.ok(alertIn(P()), 'the 409 is shown');
  assert.equal(confirmOf(REDIS).disabled, true, 'Confirm is disabled after a 409 that changed the status');
  confirmOf(REDIS).click();
  await settle();
  assert.equal(promotePosts().length, 1, 'a second Confirm sends no POST');
  assert.match(text(rowOf(REDIS)), /dropped/i, 'the row shows the new status');
  assert.equal(fieldIn(rowOf(REDIS), /summary/i)?.value, 'Typed before the change', 'the typed text is kept');
  assert.match(text(rowOf(REDIS)), /re-?open|open again|重新打开/i, 'the row says to cancel and reopen');
});

it('after a 409 that changed the status, Cancel and reopen: Confirm then posts status "dropped"', async () => {
  reset();
  await mount('demo');
  await openAllFilter();
  await openForm(REDIS, 'promote');
  setValue(fieldIn(rowOf(REDIS), /summary/i), 'Typed before the change');
  setCandidate('c_alpha1', 'dropped');
  confirmOf(REDIS).click();
  await settle();
  cancelOf(REDIS).click();
  await settle();
  assert.equal(fieldIn(rowOf(REDIS), /summary/i), undefined, 'Cancel closes the form');
  assert.equal(promotePosts().length, 1, 'Cancel sends nothing');
  await openForm(REDIS, 'promote');
  assert.equal(confirmOf(REDIS).disabled, false, 'the reopened form can be confirmed');
  confirmOf(REDIS).click();
  await settle();
  const posts = promotePosts();
  assert.equal(posts.length, 2, 'one more POST after the reopen');
  assert.equal(posts[1].body.status, 'dropped', 'the body carries the status the person now sees');
});

it('Drop: 409 after the candidate became held disables Confirm, a second click sends nothing', async () => {
  reset();
  await mount('demo');
  await openAllFilter();
  await openForm(REDIS, 'drop');
  setValue(fieldIn(rowOf(REDIS), /reason/i), 'Duplicate of an older note');
  setCandidate('c_alpha1', 'held');
  confirmOf(REDIS).click();
  await settle();
  assert.equal(dropPosts().length, 1, 'the first Confirm sends one POST');
  assert.equal(confirmOf(REDIS).disabled, true, 'Confirm is disabled after a 409 that changed the status');
  confirmOf(REDIS).click();
  await settle();
  assert.equal(dropPosts().length, 1, 'a second Confirm sends no POST');
  assert.match(text(rowOf(REDIS)), /held/i, 'the row shows the new status');
  assert.equal(fieldIn(rowOf(REDIS), /reason/i)?.value, 'Duplicate of an older note', 'the typed reason is kept');
});

it('409 with the status unchanged (an audit is running): Confirm stays enabled and a retry posts again', async () => {
  reset();
  await mount('demo');
  await openAllFilter();
  await openForm(REDIS, 'promote');
  setValue(fieldIn(rowOf(REDIS), /summary/i), 'Typed by me');
  force.promote = { status: 409, error: 'An audit is running for this candidate' };
  confirmOf(REDIS).click();
  await settle();
  assert.ok(alertIn(P()).textContent.includes('An audit is running'), 'the server text is shown');
  assert.equal(confirmOf(REDIS).disabled, false, 'Confirm stays enabled when the status did not change');
  confirmOf(REDIS).click();
  await settle();
  assert.equal(promotePosts().length, 2, 'the retry sends a second POST');
  assert.equal(promotePosts()[1].body.summary, 'Typed by me', 'the retry carries the typed text');
});

it('400 and 503 leave Confirm enabled, and a retry posts again', async () => {
  for (const [status, error] of [[400, 'Summary is required'], [503, 'No working embedder']]) {
    reset();
    await mount('demo');
    await openAllFilter();
    await openForm(REDIS, 'promote');
    setValue(fieldIn(rowOf(REDIS), /summary/i), 'Typed by me');
    force.promote = { status, error };
    confirmOf(REDIS).click();
    await settle();
    assert.ok(alertIn(P()).textContent.includes(error), status + ': the server text is shown');
    assert.equal(confirmOf(REDIS).disabled, false, status + ': Confirm stays enabled');
    confirmOf(REDIS).click();
    await settle();
    assert.equal(promotePosts().length, 2, status + ': the retry sends a second POST');
    assert.equal(promotePosts()[1].body.status, 'pending', status + ': the retry carries the status the person saw');
  }
});

it('409 and the detail request fails: Confirm is disabled until Cancel and reopen', async () => {
  reset();
  await mount('demo');
  await openAllFilter();
  await openForm(REDIS, 'promote');
  setValue(fieldIn(rowOf(REDIS), /summary/i), 'Typed before the change');
  setCandidate('c_alpha1', 'dropped');
  force.item = { status: 500, error: 'Detail failed' }; // the read of the current status after the 409
  confirmOf(REDIS).click();
  await settle();
  assert.ok(alertIn(P()), 'the 409 is shown');
  assert.equal(confirmOf(REDIS).disabled, true, 'Confirm is disabled when the current status cannot be read');
  confirmOf(REDIS).click();
  await settle();
  assert.equal(promotePosts().length, 1, 'a second Confirm sends no POST');
  cancelOf(REDIS).click();
  await settle();
  await openForm(REDIS, 'promote');
  assert.equal(confirmOf(REDIS).disabled, false, 'the reopened form can be confirmed');
  confirmOf(REDIS).click();
  await settle();
  const posts = promotePosts();
  assert.equal(posts.length, 2, 'one POST after the reopen');
  assert.equal(posts[1].body.status, 'dropped', 'the body carries the status the person now sees');
});

// ---- the task on each row, from source.task -------------------------------------------------
it('shows each candidate task on its row, read from source.task, without expanding the row', async () => {
  reset();
  await mount('demo');
  await openAllFilter();
  assert.match(text(rowOf('Plain pending fact')), /\bt7\b/, 'a pending row shows its task t7');
  assert.match(text(rowOf('Local ffmpeg is version 6.1')), /\bt6\b/, 'a held row shows its task t6');
  assert.equal(itemReqs().length, 0, 'the task is on the row: no detail was loaded');
});

// ---- a successful drop refreshes the memory list -------------------------------------------
it('a successful drop reads /api/memories again', async () => {
  reset();
  await mount('demo');
  await openForm(REDIS, 'drop');
  setValue(fieldIn(rowOf(REDIS), /reason/i), 'Duplicate of an older note');
  const memoryBefore = reqs('GET', '/api/memories').length;
  confirmOf(REDIS).click();
  await settle();
  assert.equal(dropPosts().length, 1, 'one drop POST');
  assert.ok(reqs('GET', '/api/memories').length > memoryBefore, 'MemoryPanel is read again after the drop');
});

// ---- run every case, report each failure, print the verdict --------------------------------
const failures = [];
for (const { name, fn } of cases) {
  try {
    await fn();
    console.log('ok   - ' + name);
  } catch (e) {
    failures.push(name);
    console.log('FAIL - ' + name + '\n       ' + String(e.message).split('\n').slice(0, 4).join('\n       '));
  }
}
if (failures.length) {
  console.log(`${failures.length} of ${cases.length} staging-panel cases failed`);
  process.exit(1);
}
console.log('STAGING OK');
