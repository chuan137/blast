// Settings page (?view=settings): the server-wide settings. GET /api/settings lists every key with its value,
// source (default / file / flag / env), editable flag and when a change takes effect; each control saves on
// change with POST /api/settings {changes: {key: value|null}} and the answer is the same payload as the GET.
//
// props: task (the selected task or null, for the link to its Audit page), onAudit(), onClose() (the × in the header), fetcher (tests only)
import { useState, useEffect } from 'preact/hooks';
import { html } from './html.js';

const EFFECT = { 'next run': 'applies to the next run', 'next declare': 'applies to tasks declared from now on', restart: 'restart the server to change' };
const ROLES = ['planner', 'explorer', 'implementer', 'reviewer', 'chair', 'discussant'];
const FIELDS = { model: 'Model', timeout: 'Timeout (seconds)', max_running: 'Max at a time', resume_within: 'Resume a session younger than (seconds)' };

export function sourceHint(row) {
  if (row.source === 'flag' && row.flag) return `set by ${row.flag} on the server · restart the server to change`;
  const effect = EFFECT[row.effect] || row.effect || '';
  return row.source === 'env' ? 'set in the environment · ' + effect : [row.source, effect].filter(Boolean).join(' · ');
}

function Row({ label, hint, children }) {
  return html`<div class="ts-row">
    <div class="ts-info"><div class="ts-label">${label}</div>${hint ? html`<div class="ts-hint">${hint}</div>` : null}</div>
    <div class="ts-ctl">${children}</div></div>`;
}

function Control({ row, busy, save }) {
  const locked = busy || !row.editable;
  if (row.choices) {
    return html`<select class=${'ts-input' + (row.source === 'file' ? ' is-set' : '')} disabled=${locked} value=${row.value}
      onChange=${(e) => save(row.key, e.target.value)}>
      ${row.choices.map((m) => html`<option key=${m} value=${m}>${m}</option>`)}</select>`;
  }
  const whole = Number.isInteger(row.default) && row.key !== 'new_task.max_cost_usd' && row.key !== 'comment_budget_usd' && !row.key.startsWith('codex_rates.');
  return html`<input class="ts-input ts-num" type="number" min=${row.min} max=${row.max} step=${whole ? 1 : 'any'} disabled=${locked}
    value=${row.value} key=${row.key + ':' + row.value}
    onChange=${(e) => { const v = Number(e.target.value); if (e.target.value !== '' && !Number.isNaN(v) && v !== row.value) save(row.key, v); }} />`;
}

function SettingRow({ row, label, busy, save }) {
  const changed = row.editable && row.source === 'file';
  return html`<${Row} label=${label || row.label} hint=${sourceHint(row)}>
    <${Control} row=${row} busy=${busy} save=${save} />
    ${changed ? html`<a href="#" class="ts-reset" onClick=${(e) => { e.preventDefault(); if (!busy) save(row.key, null); }}>reset</a>` : null}
  <//>`;
}

const show = (v) => (v === null || v === undefined || v === '' ? '—' : String(v));

export function SettingsPage({ task, onAudit, onClose, fetcher }) {
  const f = fetcher || ((...a) => fetch(...a));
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
  if (!data) return html`<div class="ts"><header class="ts-head"><h2>Settings</h2>${onClose ? html`<button class="icon-btn ts-close" onClick=${onClose} title="Close settings (Esc)" aria-label="Close settings"><svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg></button>` : null}</header>${err ? html`<div class="ts-err">${err}</div>` : html`<div class="ts-hint">Loading…</div>`}</div>`;
  const keys = data.keys || [];
  const byKey = Object.fromEntries(keys.map((k) => [k.key, k]));
  const srv = data.server || {};
  const line = srv.running
    ? 'Agent server: running' + (srv.pid ? ` (pid ${srv.pid})` : '')
    : 'Agent server not running: changes apply when it starts';
  const one = (key, label) => byKey[key] ? html`<${SettingRow} key=${key} row=${byKey[key]} label=${label} busy=${busy} save=${save} />` : null;
  const readOnly = keys.filter((k) => !k.editable && k.effect === 'restart');
  return html`
    <div class="ts st" data-settings>
      <header class="ts-head"><h2>Settings</h2><span class="ts-hint">${line}</span>${onClose ? html`<button class="icon-btn ts-close" onClick=${onClose} title="Close settings (Esc)" aria-label="Close settings"><svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg></button>` : null}</header>
      <div class="ts-hint st-file">${data.file}</div>
      <h3 class="st-h">Roles</h3>
      ${ROLES.map((role) => html`<div class="ts-card" key=${role}>
        <div class="ts-label st-role">${role}</div>
        ${Object.keys(FIELDS).map((f2) => one(`roles.${role}.${f2}`, FIELDS[f2]))}
      </div>`)}
      <h3 class="st-h">Limits</h3>
      <div class="ts-card">
        ${byKey.max_attempts ? html`<${Row} label="Attempts per item" hint="The default a task can override with its own setting; not a cap.">
          <${Control} row=${byKey.max_attempts} busy=${busy} save=${save} />
          ${byKey.max_attempts.source === 'file' ? html`<a href="#" class="ts-reset" onClick=${(e) => { e.preventDefault(); save('max_attempts', null); }}>reset</a>` : null}
        <//>` : null}
        ${one('comment_budget_usd', 'Comment-turn budget ($)')}
      </div>
      <h3 class="st-h">Codex rates</h3>
      <div class="ts-card">
        <div class="ts-hint">Codex reports tokens only; its runs' cost is estimated at these USD per 1M tokens and counts toward each task's cost cap. A value set here applies to every Codex model.</div>
        ${one('codex_rates.input', 'Uncached input ($ / 1M, estimate)')}
        ${one('codex_rates.cached_input', 'Cached input ($ / 1M, estimate)')}
        ${one('codex_rates.output', 'Output ($ / 1M, estimate)')}
      </div>
      <h3 class="st-h">New tasks</h3>
      <div class="ts-card">${one('new_task.max_cost_usd', 'Default cost cap ($)')}</div>
      <h3 class="st-h">Per task</h3>
      <div class="ts-card"><${Row} label="Set on each task's Audit page" hint="Run state, cost cap, attempts, director and models">
        ${task ? html`<a href="#" class="ts-reset" onClick=${(e) => { e.preventDefault(); onAudit && onAudit(); }}>Open Audit of ${task.title || task.id}</a>` : html`<span class="ts-hint">Select a task first</span>`}
      <//></div>
      <h3 class="st-h">Server (read-only)</h3>
      <div class="ts-card">
        ${readOnly.length ? readOnly.map((k) => html`<${Row} key=${k.key} label=${k.label} hint=${k.hint || EFFECT.restart}>
          <span class="st-ro">${show(k.value)}</span><//>`) : html`<div class="ts-hint">Shown while the agent server runs</div>`}
      </div>
      ${err ? html`<div class="ts-err">${err}</div>` : null}
    </div>`;
}
