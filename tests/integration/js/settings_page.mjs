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
  row('roles.explorer.model', 'model', 'sonnet', { choices: ['haiku', 'sonnet', 'opus'] }),
  row('roles.explorer.timeout', 'timeout', 900, { source: 'file', default: 600 }),
  row('roles.implementer.model', 'model', 'sonnet', { choices: ['sonnet'], source: 'flag', editable: false, flag: '--implementer-model' }),
  row('max_attempts', 'attempts', 3),
  row('comment_budget_usd', 'budget', 1),
  row('new_task.max_cost_usd', 'cap', 5, { effect: 'next declare' }),
  { key: 'server.port', label: 'port', value: 8765, source: 'flag', editable: false, effect: 'restart', hint: '' },
], server: { running: true, pid: 42 }, file: '/h/settings.json' };
const calls = [];
const fetcher = (url, opts) => { calls.push([url, opts && JSON.parse(opts.body)]);
  if (opts && opts.body) { const c = JSON.parse(opts.body).changes; payload = { ...payload, keys: payload.keys.map(k => k.key in c ? { ...k, value: c[k.key] === null ? k.default : c[k.key], source: c[k.key] === null ? 'default' : 'file' } : k) }; }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) }); };
const c = document.getElementById('c');
let audit = 0;
ui.renderSettings(c, { task: { id: 't1', title: 'Demo' }, onAudit: () => audit++, fetcher });
await tick();
const text = () => c.textContent;
for (const s of ['Roles', 'Limits', 'New tasks', 'Per task', 'Server (read-only)', 'running', '/h/settings.json', 'not a cap']) assert.ok(text().includes(s), s);
assert.ok(text().includes('set by --implementer-model on the server'));
assert.ok(text().includes('applies to tasks declared from now on'));
assert.ok(text().includes('8765'));
// flag-pinned: read-only
assert.ok([...c.querySelectorAll('select')].some(s => s.disabled), 'pinned select disabled');
// change saves at once
const sel = c.querySelector('select:not([disabled])');
sel.value = 'opus'; sel.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
await tick();
assert.deepEqual(calls.at(-1), ['/api/settings', { changes: { 'roles.explorer.model': 'opus' } }]);
// reset link only on changed (file) values
const resets = c.querySelectorAll('.ts-reset');
const resetLinks = [...resets].filter(a => a.textContent === 'reset');
assert.equal(resetLinks.length, 2);
resetLinks[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true, cancelable: true }));
await tick();
assert.ok(calls.some(([u, b]) => b && b.changes['roles.explorer.timeout'] === null));
// per-task link
[...c.querySelectorAll('.ts-reset')].find(a => a.textContent.startsWith('Open Audit')).dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true, cancelable: true }));
assert.equal(audit, 1);
console.log('SETTINGS OK');
