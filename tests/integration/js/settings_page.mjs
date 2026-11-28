import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node','Element','HTMLElement','Text','MouseEvent','Event']) globalThis[k] = dom.window[k];
await import(process.env.STATIC + '/app/index.js');
const ui = globalThis.window.blastUI;
const tick = async () => { await new Promise(r => setTimeout(r, 150)); for (let i = 0; i < 6; i++) await new Promise(r => setTimeout(r, 0)); };
const row = (key, label, value, o = {}) => ({ key, label, value, default: value, source: 'default', editable: true, effect: 'next run', min: 1, max: 100, ...o });
let payload = { keys: [
  row('roles.explorer.model', 'model', 'sonnet', { choices: ['haiku', 'sonnet', 'opus', 'codex'] }),
  row('roles.explorer.timeout', 'timeout', 900, { source: 'file', default: 600 }),
  row('roles.implementer.model', 'model', 'sonnet', { choices: ['sonnet'], source: 'flag', editable: false, flag: '--implementer-model' }),
  row('roles.reviewer.model', 'model', 'opus', { choices: ['haiku', 'sonnet', 'opus', 'codex'] }),
  row('roles.chair.model', 'model', 'codex:gpt-5.1-codex', { choices: ['opus', 'codex'], source: 'flag', editable: false }),
  row('roles.discussant.model', 'model', 'codex', { choices: ['sonnet', 'codex'], source: 'flag', editable: false }),
  row('max_attempts', 'attempts', 3),
  row('comment_budget_usd', 'budget', 1),
  row('new_task.max_cost_usd', 'cap', 5, { effect: 'next declare' }),
  row('codex_rates.input', 'input', 1.25, { min: 0 }),
  { key: 'server.port', label: 'port', value: 8765, source: 'flag', editable: false, effect: 'restart', hint: '' },
], server: { running: true, pid: 42 }, file: '/h/settings.json' };
const calls = [];
const languages = { demo: null, other: 'German' };
const fetcher = (url, opts) => { calls.push([url, opts && JSON.parse(opts.body)]);
  if (url.startsWith('/api/projects/config?')) {
    const project = new URL(url, 'http://localhost').searchParams.get('project');
    if (opts?.body) languages[project] = JSON.parse(opts.body).lang;
    return Promise.resolve({ ok: true, json: async () => ({ project, lang: languages[project] }) });
  }
  if (opts && opts.body) { const c = JSON.parse(opts.body).changes; payload = { ...payload, keys: payload.keys.map(k => k.key in c ? { ...k, value: c[k.key] === null ? k.default : c[k.key], source: c[k.key] === null ? 'default' : 'file' } : k) }; }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) }); };
const c = document.getElementById('c');
let audit = 0;
ui.renderSettings(c, { project: 'demo', task: { id: 't1', title: 'Demo' }, onAudit: () => audit++, fetcher });
await tick();
const text = () => c.textContent;
for (const s of ['Global defaults', 'Roles', 'Limits', 'New tasks', 'Project and task settings', 'running', '/h/settings.json']) assert.ok(text().includes(s), s);
assert.ok(text().includes('can override that default'));
assert.ok(text().includes('applies to tasks declared from now on'));
const table = c.querySelector('table');
assert.equal(table.tBodies[0].rows.length, 6);
assert.deepEqual([...table.tHead.rows[0].cells].map(cell => cell.textContent || cell.getAttribute('aria-label')), ['Role', 'Model', 'Timeout (s)', 'Max at a time', 'Resume within (s)', 'Model reset']);
// flag-pinned: read-only
const pinned = table.querySelector('select[aria-label="implementer Model"]');
assert.ok(pinned.disabled, 'pinned select disabled');
assert.ok(pinned.closest('td').textContent.includes('--implementer-model'));
const [rates, server] = c.querySelectorAll('details');
assert.equal(rates.querySelector('summary').textContent, 'Codex rates');
assert.equal(server.querySelector('summary').textContent, 'Server (read-only)');
assert.ok(!rates.open && !server.open);
assert.ok([...server.querySelectorAll('p')].some(p => p.textContent === 'Agent server: running (pid 42)'));
assert.ok(!c.querySelector('section').textContent.includes('pid 42'));
server.querySelector('summary').click();
assert.ok(server.open && server.textContent.includes('8765'));
rates.querySelector('summary').click();
assert.ok(rates.open);
const rate = rates.querySelector('input');
rate.value = '1.75'; rate.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
await tick();
assert.deepEqual(calls.at(-1), ['/api/settings', { changes: { 'codex_rates.input': 1.75 } }]);
assert.ok(rates.open, 'saving keeps the disclosure open');
// change saves at once
const sel = c.querySelector('select:not([disabled])');
assert.deepEqual([...sel.options].map(option => option.value), ['haiku', 'sonnet', 'opus']);
sel.value = 'opus'; sel.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
await tick();
assert.deepEqual(calls.at(-1), ['/api/settings', { changes: { 'roles.explorer.model': 'opus' } }]);
// reset link only on changed (file) values
const explorer = sel.closest('tr');
const modelReset = explorer.lastElementChild.querySelector('.ts-reset');
assert.equal(modelReset.getAttribute('aria-label'), 'Reset explorer Model');
assert.equal(sel.closest('td').querySelector('.ts-reset'), null);
assert.equal(table.querySelectorAll('.ts-reset').length, 2);
modelReset.click();
await tick();
assert.deepEqual(calls.at(-1), ['/api/settings', { changes: { 'roles.explorer.model': null } }]);
assert.equal(sel.value, 'sonnet');
assert.equal(explorer.lastElementChild.querySelector('.ts-reset'), null);
explorer.querySelector('[aria-label="Reset explorer Timeout (s)"]').click();
await tick();
assert.ok(calls.some(([u, b]) => b?.changes?.['roles.explorer.timeout'] === null));
// Explicit GPT-6.2 choices are offered to the reviewer, with Codex IDs on the wire.
const reviewer = table.querySelector('[aria-label="reviewer Model"]');
const gptModels = ['gpt-6.2-sol', 'gpt-6.2-astra'];
assert.deepEqual([...reviewer.querySelectorAll('option[value^="codex:"]')].map(option => option.textContent), gptModels);
assert.equal(table.querySelectorAll('option[value="codex"]:not([hidden])').length, 0);
assert.equal(table.querySelector('[aria-label="chair Model"]').value, 'codex:gpt-5.1-codex');
const discussant = table.querySelector('[aria-label="discussant Model"]');
assert.equal(discussant.value, 'codex');
assert.ok(discussant.selectedOptions[0].hidden && discussant.selectedOptions[0].disabled);
reviewer.value = 'codex:gpt-6.2-sol';
reviewer.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
await tick();
assert.deepEqual(calls.at(-1), ['/api/settings', { changes: { 'roles.reviewer.model': 'codex:gpt-6.2-sol' } }]);
assert.equal(reviewer.selectedOptions[0].textContent, 'gpt-6.2-sol');
// per-task link
[...c.querySelectorAll('.ts-reset')].find(a => a.textContent.startsWith('Open Audit')).dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true, cancelable: true }));
assert.equal(audit, 1);
const language = () => c.querySelector('[aria-label="Default agent language"]');
assert.equal(language().value, '');
language().value = 'English';
language().dispatchEvent(new dom.window.Event('input', { bubbles: true }));
ui.renderSettings(c, { project: 'demo', task: null, fetcher });
assert.equal(language().value, 'English');
language().dispatchEvent(new dom.window.Event('change', { bubbles: true }));
await tick();
assert.deepEqual(calls.at(-1), ['/api/projects/config?project=demo', { lang: 'English' }]);
c.querySelector('[aria-label="Reset Default agent language"]').click();
await tick();
assert.deepEqual(calls.at(-1), ['/api/projects/config?project=demo', { lang: null }]);
assert.equal(language().value, '');
ui.renderSettings(c, { project: 'other', task: null, fetcher });
await tick();
assert.equal(language().value, 'German');
console.log('SETTINGS OK');
