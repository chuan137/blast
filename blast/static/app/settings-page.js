// Settings page (?view=settings). GET /api/settings lists the server-wide settings with their values,
// source (default / file / flag / env), editable flag and when a change takes effect; each control saves on
// change with POST /api/settings {changes: {key: value|null}} and the answer is the same payload as the GET.
//
// props: project ID, selected task (for its Audit link), onAudit(), fetcher (tests only)
import { useState, useEffect } from 'preact/hooks';
import { html } from './html.js';

const ROLES = ['planner', 'explorer', 'implementer', 'reviewer', 'chair', 'discussant'];
const FIELDS = { model: 'Model', timeout: 'Timeout (s)', max_running: 'Max at a time', resume_within: 'Resume within (s)' };
const REVIEWER_GPT_MODELS = ['codex:gpt-6.2-sol', 'codex:gpt-6.2-astra'];
const codexModelLabel = (model) => model.replace(/^codex:/, '');

function Row({ label, children }) {
  return html`<div class="ts-row">
    <div class="ts-info ts-label">${label}</div>
    <div class="ts-ctl">${children}</div></div>`;
}

function Control({ row, label, busy, save }) {
  const locked = busy || !row.editable;
  if (row.choices) {
    const choices = new Set(row.choices);
    if (row.key === 'roles.reviewer.model' && choices.has('codex')) {
      for (const model of REVIEWER_GPT_MODELS) choices.add(model);
    }
    choices.delete('codex');
    // Keep existing Codex values visible when they are outside the selectable list.
    const savedCodex = !choices.has(row.value) && (row.value === 'codex' || row.value.startsWith('codex:'));
    return html`<select class="ts-input" aria-label=${label} title=${codexModelLabel(row.value)} disabled=${locked} value=${row.value}
      onChange=${(e) => save(row.key, e.target.value)}>
      ${savedCodex ? html`<option value=${row.value} hidden disabled>${codexModelLabel(row.value)}</option>` : null}
      ${Array.from(choices, (m) => html`<option key=${m} value=${m}>${codexModelLabel(m)}</option>`)}</select>`;
  }
  const whole = Number.isInteger(row.default) && row.key !== 'new_task.max_cost_usd' && row.key !== 'comment_budget_usd' && !row.key.startsWith('codex_rates.');
  return html`<input class="ts-input ts-num" aria-label=${label} type="number" min=${row.min} max=${row.max} step=${whole ? 1 : 'any'} disabled=${locked}
    value=${row.value} key=${row.key + ':' + row.value}
    onChange=${(e) => { const v = Number(e.target.value); if (e.target.value !== '' && !Number.isNaN(v) && v !== row.value) save(row.key, v); }} />`;
}

function ResetSetting({ row, label, busy, save }) {
  if (!row?.editable || row.source !== 'file') return null;
  return html`<a href="#" class="ts-reset" aria-label=${`Reset ${label}`} onClick=${(e) => { e.preventDefault(); if (!busy) save(row.key, null); }}>reset</a>`;
}

function SettingControl({ row, label, busy, save, inlineReset = true }) {
  const changed = row.editable && row.source === 'file';
  const source = { flag: row.flag || 'Server flag', env: 'Environment' }[row.source];
  return html`<div class=${'st-control' + (changed ? ' is-set' : '')}>
    <${Control} row=${row} label=${label} busy=${busy} save=${save} />
    ${inlineReset ? html`<${ResetSetting} row=${row} label=${label} busy=${busy} save=${save} />` : null}
    ${source ? html`<span class="ts-hint st-source">${source}</span>` : null}
  </div>`;
}

const show = (v) => (v === null || v === undefined || v === '' ? '—' : String(v));

const request = (...args) => fetch(...args);

function ProjectLanguage({ project, fetcher }) {
  const [lang, setLang] = useState(undefined);
  const [draft, setDraft] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const url = '/api/projects/config?project=' + encodeURIComponent(project);
  const read = async (res) => {
    const body = await res.json();
    if (!res.ok) throw new Error(body.error || 'Could not read project settings');
    setLang(body.lang);
    setDraft(body.lang ?? '');
  };
  useEffect(() => { fetcher(url).then(read).catch((e) => setError(e.message)); }, [url]);
  const save = async (value) => {
    setBusy(true);
    setError('');
    try {
      await read(await fetcher(url, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ lang: value }),
      }));
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const label = 'Default agent language';
  return html`<div>
    <${Row} label=${label}>
      <input class="ts-input" type="text" aria-label=${label} value=${draft}
        placeholder="No default" disabled=${busy || lang === undefined}
        onInput=${(event) => setDraft(event.currentTarget.value)}
        onChange=${(event) => {
          const value = event.currentTarget.value.trim() || null;
          setDraft(value ?? '');
          if (value !== lang) save(value);
        }}
        onKeyDown=${(event) => { if (event.key === 'Enter' && !event.isComposing) event.currentTarget.blur(); }} />
      <${ResetSetting} row=${{ editable: true, source: lang ? 'file' : 'default' }} label=${label}
        busy=${busy} save=${() => save(null)} />
    <//>
    <p class="ts-hint">Applies to agent output in ${project}. A work item can override it.</p>
    ${error ? html`<div class="ts-err" role="alert">${error}</div>` : null}
  </div>`;
}

export function SettingsPage({ project, task, onAudit, fetcher = request }) {
  const f = fetcher;
  const [data, setData] = useState(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const take = (res) => res.json().catch(() => ({})).then((body) => {
    if (!res.ok) throw new Error(body.error || 'Could not save');
    setData(body);
  });
  useEffect(() => { f('/api/settings').then(take).catch((e) => setErr(String((e && e.message) || e))); }, []);
  const save = (key, value) => {
    if (busy) return;
    setBusy(true); setErr('');
    f('/api/settings', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ changes: { [key]: value } }) })
      .then(take).catch((e) => setErr(String((e && e.message) || e))).finally(() => setBusy(false));
  };
  if (!data) return html`<div class="ts st">${err ? html`<div class="ts-err">${err}</div>` : html`<div class="ts-hint">Loading…</div>`}</div>`;
  const keys = data.keys || [];
  const byKey = Object.fromEntries(keys.map((k) => [k.key, k]));
  const srv = data.server || {};
  const line = srv.running
    ? 'Agent server: running' + (srv.pid ? ` (pid ${srv.pid})` : '')
    : 'Agent server not running: changes apply when it starts';
  const one = (key, label) => byKey[key] ? html`<${Row} key=${key} label=${label}>
    <${SettingControl} row=${byKey[key]} label=${label} busy=${busy} save=${save} />
  <//>` : null;
  const readOnly = keys.filter((k) => !k.editable && k.effect === 'restart');
  return html`
    <div class="ts st" data-settings>
      <section aria-labelledby="st-global">
        <h3 id="st-global" class="st-heading">Global defaults</h3>
        <p class="ts-hint">Defaults for all projects. Edits save automatically to <code class="st-file">${data.file}</code>.</p>
        <section class="st-section" aria-labelledby="st-roles">
          <h4 id="st-roles" class="st-title">Roles</h4>
          <p class="ts-hint">Changes apply to the next run. Resume within sets the maximum age of a session the planner can resume. Fields set by a server flag require a restart to change.</p>
          <div class="st-table-wrap" role="region" aria-labelledby="st-roles" tabindex="0">
            <table class="st-roles" aria-labelledby="st-roles">
              <thead><tr><th scope="col">Role</th>${Object.values(FIELDS).map((label) => html`<th scope="col" key=${label}>${label}</th>`)}<th scope="col" class="st-model-reset" aria-label="Model reset"></th></tr></thead>
              <tbody>${ROLES.map((role) => html`<tr key=${role}>
                <th scope="row">${role}</th>
                ${Object.entries(FIELDS).map(([field, label]) => {
                  const row = byKey[`roles.${role}.${field}`];
                  return html`<td key=${field}>${row
                    ? html`<${SettingControl} row=${row} label=${`${role} ${label}`} busy=${busy} save=${save} inlineReset=${field !== 'model'} />`
                    : html`<span class="st-empty" aria-label="Not applicable">—</span>`}</td>`;
                })}
                <td class="st-model-reset"><${ResetSetting} row=${byKey[`roles.${role}.model`]} label=${`${role} Model`} busy=${busy} save=${save} /></td>
              </tr>`)}</tbody>
            </table>
          </div>
        </section>
        <section class="st-section" aria-labelledby="st-limits">
          <h4 id="st-limits" class="st-title">Limits</h4>
          <p class="ts-hint">Items use their own attempt limits until you set a global default here. A task can override that default. Comment-turn budget changes apply to the next run.</p>
          ${one('max_attempts', 'Attempts per item')}
          ${one('comment_budget_usd', 'Comment-turn budget ($)')}
        </section>
        <section class="st-section" aria-labelledby="st-new">
          <h4 id="st-new" class="st-title">New tasks</h4>
          <p class="ts-hint">This cost cap applies to tasks declared from now on.</p>
          ${one('new_task.max_cost_usd', 'Default cost cap ($)')}
        </section>
        <details class="st-section">
          <summary class="st-title">Codex rates</summary>
          <p class="ts-hint">Estimated USD per million tokens. Estimates count toward each task’s cost cap. Overrides apply to all Codex models on the next run.</p>
          ${one('codex_rates.input', 'Uncached input')}
          ${one('codex_rates.cached_input', 'Cached input')}
          ${one('codex_rates.output', 'Output')}
        </details>
      </section>
      <section class="st-group" aria-labelledby="st-project-task">
        <h3 id="st-project-task" class="st-heading">Project and task settings</h3>
        <p class="ts-hint">Each project keeps its configuration in its own <code>project.json</code>. Use a task’s Audit page to manage its run state, cost cap, attempts, director and models.</p>
        ${project ? html`<${ProjectLanguage} key=${project} project=${project} fetcher=${fetcher} />` : null}
        ${task ? html`<a href="#" class="ts-reset st-audit" onClick=${(e) => { e.preventDefault(); onAudit && onAudit(); }}>Open Audit of ${task.title || task.id}</a>` : html`<p class="ts-hint st-audit">Select a task first</p>`}
      </section>
      <details class="st-group">
        <summary class="st-heading">Server (read-only)</summary>
        <p class="ts-hint">${line}</p>
        ${readOnly.length ? html`<p class="ts-hint">Startup flags and environment variables take effect when the server starts.</p>
          ${readOnly.map((k) => html`<${Row} key=${k.key} label=${k.label}><span class="st-ro">${show(k.value)}</span><//>`)}` : html`<p class="ts-hint">Shown while the agent server runs.</p>`}
      </details>
      ${err ? html`<div class="ts-err" role="alert">${err}</div>` : null}
    </div>`;
}
