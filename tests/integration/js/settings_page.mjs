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
  row('roles.planner.model', 'model', 'opus', { choices: ['sonnet', 'opus', 'codex'] }),
  row('roles.explorer.model', 'model', 'sonnet', { choices: ['haiku', 'sonnet', 'opus', 'codex'] }),
  row('roles.explorer.timeout', 'timeout', 900, { source: 'file', default: 600 }),
  row('roles.implementer.model', 'model', 'sonnet', { choices: ['sonnet'], source: 'flag', editable: false, flag: '--implementer-model' }),
  row('roles.reviewer.model', 'model', 'opus', { choices: ['haiku', 'sonnet', 'opus', 'codex', 'copilot'] }),
  row('roles.chair.model', 'model', 'codex:gpt-5.1-codex', { choices: ['opus', 'codex'], source: 'flag', editable: false }),
  row('roles.discussant.model', 'model', 'codex', { choices: ['sonnet', 'codex'], source: 'flag', editable: false }),
  row('lang', 'Default agent language', 'en'),
  row('max_attempts', 'attempts', 3),
  row('comment_budget_usd', 'budget', 1),
  row('new_task.max_cost_usd', 'cap', 5, { effect: 'next declare' }),
  row('codex_rates.input', 'input', 1.25, { min: 0 }),
  { key: 'server.port', label: 'port', value: 8765, source: 'flag', editable: false, effect: 'restart', hint: '' },
], server: { running: true, pid: 42 }, file: '/h/settings.json' };
for (const role of ['planner', 'explorer', 'implementer', 'reviewer', 'chair', 'discussant']) {
  payload.keys.push(row('roles.' + role + '.effort', 'effort', 'medium', {choices: ['low', 'medium', 'high']}));
}
const projects = {
  demo: { lang: null, models: {}, efforts: {} },
  other: { lang: 'German', models: {}, efforts: {} },
  fleets: { lang: null, models: {}, efforts: {} },
  broken: { lang: null, models: {}, efforts: {} },
  haiproxy: { lang: null, models: {}, efforts: {} },
  emptycat: { lang: null, models: {}, efforts: {} },
};
const cell = (model, sandbox, o = {}) => ({model, runtime: 'claude', allowed: true, sandbox, learning: false, reason: null, ...o});
const matrix = {fleet: 'coding', models: ['sonnet', 'codex'], roles: [
  {role: 'explorer', cells: [cell('sonnet', 'on'), cell('codex', 'off', {learning: true, allowed: false})]},
  {role: 'planner', cells: [cell('sonnet', 'unsupported', {reason: 'planner cannot run under SRT'}), cell('codex', 'off')]},
]};
let sandboxReads = 0;
let sandboxFail = false;
const writes = [];
let fail = false;
let release;
let delay = false;
async function fetcher(url, opts) {
  if (url === '/api/settings') {
    assert.ok(!opts);
    return {ok: true, json: async () => payload};
  }
  const project = new URL(url, 'http://localhost').searchParams.get('project');
  if (url.startsWith('/api/projects/srt?')) {
    const runtimes = {claude: null, codex: null, copilot: 'no SRT'};
    const reviewerRuntimes = {claude: 'runtime claude runs only explorer under SRT, not profile reviewer', codex: null, copilot: 'no SRT'};
    const baseCatalog = {
      claude: ['claude-sonnet-5-5'],
      codex: ['codex:gpt-6.3-astra'],
      copilot: [],
      aliases: {codex: 'codex:gpt-6.3-astra'},
      has_claude_proxy: false,
    };
    if (project === 'haiproxy') {
      return {ok: true, json: async () => ({
        roles: {explorer: {enabled: false, reason: null, default_model: 'sonnet', runtimes, srt_runtimes: ['claude', 'codex']}},
        catalog: {
          claude: ['claude-sonnet-latest[1m]', 'claude-opus-latest[1m]'],
          codex: ['codex:gpt-6.3-astra'],
          copilot: [],
          aliases: {sonnet: 'claude-sonnet-latest[1m]', opus: 'claude-opus-latest[1m]', codex: 'codex:gpt-6.3-astra'},
          has_claude_proxy: true,
        },
      })};
    }
    if (project === 'emptycat') {
      return {ok: true, json: async () => ({
        roles: {explorer: {enabled: false, reason: null, default_model: 'sonnet', runtimes, srt_runtimes: ['claude', 'codex']}},
        catalog: {claude: [], codex: [], copilot: [], aliases: {}, has_claude_proxy: false},
      })};
    }
    return {ok: true, json: async () => ({roles: project === 'demo' ? {
      planner: {enabled: false, reason: 'profile planner has commit/merge', default_model: 'opus', runtimes: {claude: 'no', codex: 'no', copilot: 'no'}, srt_runtimes: []},
      implementer: {enabled: false, reason: 'runtime claude runs only explorer under SRT, not profile implementer', default_model: 'sonnet', runtimes: {claude: 'no', codex: null, copilot: 'no'}, srt_runtimes: []},
      explorer: {enabled: false, reason: null, default_model: 'sonnet', runtimes, srt_runtimes: ['claude', 'codex']},
      reviewer: {enabled: false, reason: null, default_model: 'opus', runtimes: reviewerRuntimes, srt_runtimes: ['codex']},
    } : {}, catalog: baseCatalog})};
  }
  if (url.startsWith('/api/projects/sandbox?')) {
    assert.ok(!opts);
    sandboxReads++;
    if (sandboxFail) return {ok: false, json: async () => ({error: 'No matrix'})};
    return {ok: true, json: async () => structuredClone(matrix)};
  }
  if (url.startsWith('/api/projects/fleet?') && project === 'demo') {
    const roles = {
      planner: {models: ['sonnet', 'opus', 'codex']},
      explorer: {models: ['haiku', 'sonnet', 'opus', 'codex']},
      implementer: {models: ['sonnet']},
      tester: {models: ['sonnet']},
      reviewer: {models: ['haiku', 'sonnet', 'opus', 'codex', 'copilot']},
      chair: {models: ['opus', 'codex']},
      discussant: {models: ['sonnet', 'codex']},
    };
    return {ok: true, json: async () => ({fleet: {roles}})};
  }
  if (url.startsWith('/api/projects/fleet?') && project === 'fleets') {
    return {ok: true, json: async () => ({fleet: {roles: {}}, available_fleets: ['coding', 'other-fleet']})};
  }
  if (url.startsWith('/api/projects/fleet?') && project === 'other') {
    const explorer = {models: ['sonnet', 'codex']};
    return {ok: true, json: async () => ({fleet: {roles: {explorer}}})};
  }
  const current = projects[project];
  if (opts) {
    const patch = JSON.parse(opts.body);
    writes.push([project, patch]);
    if (fail) return {ok: false, json: async () => ({error: 'Failed to save'})};
    if (delay) await new Promise(resolve => { release = resolve; });
    if ('max_running' in patch) current.max_running = patch.max_running;
    if ('fleet' in patch) current.fleet = patch.fleet;
    if ('lang' in patch) current.lang = patch.lang;
    for (const field of ['models', 'efforts']) {
      for (const [role, value] of Object.entries(patch[field] || {})) {
        if (value === null) delete current[field][role];
        else current[field][role] = value;
      }
    }
  }
  return {ok: true, json: async () => structuredClone({...current, project, file: '/h/projects/' + project + '/project.json'})};
}
const c = document.getElementById('c');
let save;
function render(project) {
  ui.renderSettings(c, {project, fetcher, registerSettingsSave: callback => { save = callback; }});
}
const select = label => c.querySelector('[aria-label="' + label + '"]');
function edit(label, value) {
  const node = select(label);
  node.value = value;
  node.dispatchEvent(new Event('change', {bubbles: true}));
}
const model = 'Project explorer model', effort = 'Project explorer effort', language = 'Default agent language';
render('demo');
await tick();
assert.match(c.textContent, /demo\/project.json.*overrides defaults from.*settings.json/);
assert.doesNotMatch(c.textContent, /Global defaults|Codex rates|Server \(read-only\)/);
assert.deepEqual([...c.querySelectorAll('[aria-labelledby=st-roles] thead th')].map(th => th.textContent), ['Role', 'Model', 'Effort', 'SRT']);
assert.equal(c.querySelectorAll('[aria-labelledby=st-roles] tbody tr').length, 7);
assert.deepEqual([...select(language).options].map(o => o.text), ['Global default (English)', '中文', 'English']);
assert.deepEqual([...select(effort).options].map(o => o.text), ['Global default (medium)', 'low', 'medium', 'high']);
const reviewer = select('Project reviewer model');
assert.deepEqual([...reviewer.options].map(o => o.text), ['Global default (opus)', 'haiku', 'sonnet', 'opus', 'codex (gpt-6.3-astra)', 'copilot', 'Custom model…']);
assert.equal(reviewer.querySelector('option[value="copilot:auto"]').text, 'copilot');
assert.equal(reviewer.querySelectorAll('optgroup').length, 0);
assert.ok(select(model).querySelector('option[value="codex"]'));
assert.ok(c.querySelector('button[type=submit]').disabled);
edit(model, 'codex');
edit(effort, 'high');
edit(language, 'zh');
select('Maximum concurrent runs').value = '3';
select('Maximum concurrent runs').dispatchEvent(new Event('input', {bubbles: true}));
await tick();
assert.equal(writes.length, 0);
fail = true;
c.querySelector('button[type=submit]').click();
await tick();
assert.equal(c.querySelector('[role=alert]').textContent, 'Failed to save');
assert.equal(select(effort).value, 'high');
fail = false;
delay = true;
const saving = save();
assert.equal(save(), saving);
release();
assert.equal(await saving, true);
assert.deepEqual(writes.at(-1), ['demo', {models: {explorer: 'codex'}, efforts: {explorer: 'high'}, lang: 'zh', max_running: 3}]);
render('other');
await tick();
assert.equal(select('Maximum concurrent runs').value, '');
assert.equal(select(language).value, 'German');
assert.equal(select(effort).value, '');
assert.equal(select(model).value, '');
render('demo');
await tick();
assert.equal(select('Maximum concurrent runs').value, '3');
assert.equal(select(language).value, 'zh');
assert.equal(select(effort).value, 'high');
assert.equal(select(model).value, 'codex');
delay = false;
edit(model, '');
edit(effort, '');
await tick();
assert.equal(await save(), true);
assert.deepEqual(writes.at(-1), ['demo', {models: {explorer: null}, efforts: {explorer: null}}]);
const reviewerModel = 'Project reviewer model';
edit(reviewerModel, 'codex');
await tick();
assert.equal(await save(), true);
assert.deepEqual(writes.at(-1), ['demo', {models: {reviewer: 'codex'}}]);
assert.equal(select(reviewerModel).value, 'codex');
edit(reviewerModel, '');
await tick();
assert.equal(await save(), true);
assert.deepEqual(writes.at(-1), ['demo', {models: {reviewer: null}}]);
assert.equal(select(reviewerModel).value, '');
render('other');
await tick();
assert.ok(!select(model).querySelector('option[value="opus"]'));
edit(model, 'codex');
await tick();
assert.equal(await save(), true);
assert.deepEqual(writes.at(-1), ['other', {models: {explorer: 'codex'}}]);
render('demo');
await tick();
assert.ok(select(model).querySelector('option[value="codex"]'));
render('other');
await tick();
assert.equal(select(model).value, 'codex');
// The sandbox matrix: after the Roles table, worded verdicts, greyed cells, no controls
const sandbox = () => c.querySelector('section[aria-labelledby=st-sandbox]');
const cellAt = (role, model) => [...sandbox().querySelectorAll('tbody tr')]
  .find(tr => tr.querySelector('th').textContent === role).querySelector('[data-model="' + model + '"]');
assert.equal(sandbox().previousElementSibling.getAttribute('aria-labelledby'), 'st-roles');
assert.ok(sandbox().querySelector('.st-table-wrap'));
assert.deepEqual([...sandbox().querySelectorAll('thead th')].map(th => th.textContent), ['Role', 'sonnet', 'codex']);
assert.match(cellAt('explorer', 'sonnet').textContent, /Sandbox: On.*No learning/);
assert.match(cellAt('explorer', 'codex').textContent, /Sandbox: Off.*Learning.*Not allowed for role/);
assert.ok(cellAt('explorer', 'codex').classList.contains('is-disallowed'));
assert.doesNotMatch(cellAt('planner', 'codex').textContent, /Not allowed/);
assert.match(cellAt('planner', 'sonnet').textContent, /Sandbox: Unsupported/);
assert.ok(cellAt('planner', 'sonnet').classList.contains('is-unsupported'));
assert.equal(cellAt('planner', 'sonnet').title, 'planner cannot run under SRT');
assert.equal(cellAt('explorer', 'sonnet').title, '');
assert.equal(sandbox().querySelectorAll('input, select, textarea, button, a, [contenteditable]').length, 0);
// Saving another fleet reads the matrix again; saving anything else does not
render('fleets');
await tick();
let reads = sandboxReads;
edit(language, 'zh');
await tick();
assert.equal(await save(), true);
await tick();
assert.equal(sandboxReads, reads);
const fleetSelect = c.querySelector('select[aria-label="Project fleet"]');
fleetSelect.value = 'other-fleet';
fleetSelect.dispatchEvent(new Event('change', {bubbles: true}));
await tick();
assert.equal(await save(), true);
await tick();
assert.equal(sandboxReads, reads + 1);
// A failing matrix shows its error in its own section; the rest of the page still works
sandboxFail = true;
render('broken');
await tick();
assert.equal(sandbox().querySelector('[role=alert]').textContent, 'No matrix');
assert.equal(c.querySelectorAll('[role=alert]').length, 1);
assert.ok(!sandbox().querySelector('table'));
edit(language, 'zh');
await tick();
assert.equal(await save(), true);
assert.deepEqual(writes.at(-1), ['broken', {lang: 'zh'}]);
// Sandbox matrix is collapsed inside <details> by default
assert.equal(sandbox().querySelector('details').open, false);
// SRT column cleanup: unsupported roles show "—", reviewer shows "Codex only" and auto-switches to codex on check.
render('demo');
await tick();
const box = role => c.querySelector('[aria-label="Project ' + role + ' SRT"]');
const srtCell = role => [...c.querySelectorAll('[aria-labelledby=st-roles] tbody tr')]
  .find(tr => tr.querySelector('th').textContent === role).querySelectorAll('td')[2];
const option = (role, value) => select('Project ' + role + ' model').querySelector('option[value="' + value + '"]');
const toggle = async (role, on) => { box(role).checked = on; box(role).dispatchEvent(new Event('change', {bubbles: true})); await tick(); };
assert.equal(box('planner'), null);
assert.equal(srtCell('planner').querySelector('.st-srt-na').textContent, '—');
assert.equal(srtCell('planner').textContent, '—');
assert.equal(box('implementer'), null);
assert.equal(srtCell('implementer').querySelector('.st-srt-na').textContent, '—');
assert.equal(srtCell('implementer').textContent, '—');
assert.equal(box('reviewer').disabled, false);
assert.equal(srtCell('reviewer').querySelector('.st-srt-tag').textContent, 'Codex only');
await toggle('reviewer', true);
assert.equal(select('Project reviewer model').value, 'codex');
assert.equal(option('reviewer', 'opus').disabled, true);
assert.equal(option('reviewer', 'copilot:auto').disabled, true);
assert.equal(option('reviewer', 'codex').disabled, false);
assert.equal(await save(), true);
assert.deepEqual(writes.at(-1), ['demo', {srt: {reviewer: true}, models: {reviewer: 'codex'}}]);
// Explorer on first-party alias sonnet checks cleanly with no error even when catalog is empty.
render('emptycat');
await tick();
assert.equal(box('explorer').disabled, false);
await toggle('explorer', true);
assert.equal(srtCell('explorer').querySelector('.ts-err'), null);
assert.equal(await save(), true);
assert.deepEqual(writes.at(-1), ['emptycat', {srt: {explorer: true}}]);
// Custom model input still works for pinning an explicit model id like claude-sonnet-latest[1m].
edit(model, '__custom__');
await tick();
const customInput = c.querySelector('[aria-label="Project explorer custom model"]');
assert.ok(customInput);
customInput.value = 'claude-sonnet-latest[1m]';
customInput.dispatchEvent(new Event('input', {bubbles: true}));
await tick();
assert.equal(srtCell('explorer').querySelector('.ts-err'), null);
assert.equal(await save(), true);
assert.deepEqual(writes.at(-1), ['emptycat', {models: {explorer: 'claude-sonnet-latest[1m]'}}]);
// HAI proxy catalog: compact option labels with resolved id, and "→ ..." hint when SRT uses global default.
render('haiproxy');
await tick();
assert.equal(option('explorer', 'sonnet').text, 'sonnet (claude-sonnet-latest[1m])');
assert.equal(option('explorer', 'codex').text, 'codex (gpt-6.3-astra)');
assert.equal(box('explorer').disabled, false);
await toggle('explorer', true);
assert.equal(select(model).value, '');
assert.match(srtCell('explorer').textContent, /→ claude-sonnet-latest\[1m\]/);
assert.equal(await save(), true);
assert.deepEqual(writes.at(-1), ['haiproxy', {srt: {explorer: true}}]);
console.log('SETTINGS OK');
