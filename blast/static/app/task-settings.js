// Task settings, on the Audit page: how the selected task runs. Every control saves at once
// (POST /api/tasks/config through onConfig) and the board comes back with the new state.
//
// task: { id, tags, held, max_cost_usd, max_attempts, models, model_roles, model_defaults, runs, items }
// onConfig(change) -> Promise: change is the endpoint's body without project/task
import { useState } from 'preact/hooks';
import { html } from './html.js';

const AUTO = 'auto';  // a task written before the settings file may still carry it as a tag
const STATES = [['idle', 'Not started'], ['running', 'Running'], ['paused', 'Paused']];

export function taskState(task) {
  return task.run || (task.auto ? 'running' : 'idle');
}

export function spentUsd(task) {
  return (task.runs || []).reduce((n, r) => n + (typeof r.cost_usd === 'number' ? r.cost_usd
    : r.live && typeof r.live.cost_usd === 'number' ? r.live.cost_usd : 0), 0);
}

function stateChange(from, to) {
  if (to === 'running') return { state: from === 'paused' ? 'resume' : 'start' };
  if (to === 'paused') return { state: from === 'idle' ? null : 'pause' };
  return null;  // "Not started" is a state to be in, not a thing to do (the auto tag stays once set)
}

function Row({ label, hint, children, wide }) {
  return html`<div class=${'ts-row' + (wide ? ' is-wide' : '')}>
    <div class="ts-info"><div class="ts-label">${label}</div>${hint ? html`<div class="ts-hint">${hint}</div>` : null}</div>
    <div class="ts-ctl">${children}</div></div>`;
}

export function TaskSettings({ task, onConfig }) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const [tag, setTag] = useState('');
  const state = taskState(task);
  const spent = spentUsd(task);
  const cap = task.max_cost_usd;
  const save = (change) => {
    if (!change || busy) return;
    setBusy(true); setErr('');
    Promise.resolve(onConfig(change)).catch((e) => setErr(String((e && e.message) || e))).finally(() => setBusy(false));
  };
  const addTag = () => {
    const names = tag.split(/[\s,]+/).filter(Boolean);
    if (names.length) { setTag(''); save({ add_tags: names }); }
  };
  const tags = (task.tags || []).filter((t) => t !== AUTO);
  const roles = task.model_roles || {};
  const defaults = task.model_defaults || {};
  const stateHint = { idle: 'Nothing starts until you run it', running: 'The planner starts items as they become ready',
                      paused: 'Runs in flight finish; no new items start' }[state];
  const pct = cap ? Math.min(100, (spent / cap) * 100) : 0;
  return html`
    <div class="ts" key=${task.id}>
      <header class="ts-head">
        <h2>Task settings</h2>
        <span class=${'ts-state is-' + state}><i></i>${STATES.find(([k]) => k === state)[1]}</span>
      </header>
      <div class="ts-card">
        <${Row} label="Run" hint=${stateHint}>
          <div class="ts-seg" role="group">
            ${STATES.map(([k, name]) => html`
              <button key=${k} class=${state === k ? 'is-on is-' + k : ''} disabled=${busy || (k === 'idle' && state !== 'idle') || (k === 'paused' && state === 'idle')}
                title=${k === 'idle' && state !== 'idle' ? 'Pause it instead: a started task stays set to run' : ''}
                onClick=${() => state !== k && save(stateChange(state, k))}>${name}</button>`)}
          </div>
        <//>
        <${Row} label="Cost cap" hint=${'$' + spent.toFixed(2) + ' spent' + (cap ? ' of $' + cap : '')}>
          <div class="ts-cost">
            <span class="ts-unit">$</span>
            <input class="ts-input" type="number" min="0.01" step="0.5" value=${cap == null ? '' : cap} disabled=${busy}
              onChange=${(e) => { const v = parseFloat(e.target.value); if (v > 0) save({ max_cost_usd: v }); }} />
          </div>
          ${cap ? html`<div class="ts-bar"><div style=${'width:' + pct + '%'} class=${pct >= 100 ? 'is-over' : pct >= 80 ? 'is-warn' : ''}></div></div>` : null}
        <//>
        <${Row} label="Attempts per item" hint="Overrides each item's own limit; empty keeps theirs">
          <input class="ts-input ts-num" type="number" min="1" step="1" placeholder="own" value=${task.max_attempts == null ? '' : task.max_attempts} disabled=${busy}
            onChange=${(e) => { const v = parseInt(e.target.value, 10); save({ max_attempts: v > 0 ? v : null }); }} />
        <//>
        <${Row} label="Models" hint="By role; an item's own model wins" wide>
          <div class="ts-models">
            ${Object.keys(roles).map((role) => html`
              <label key=${role}><span>${role}</span>
                <select class=${'ts-input' + ((task.models || {})[role] ? ' is-set' : '')} disabled=${busy} value=${(task.models || {})[role] || ''}
                  onChange=${(e) => save({ models: { ...(task.models || {}), [role]: e.target.value } })}>
                  <option value="">${defaults[role] ? `default (${defaults[role]})` : 'default'}</option>
                  ${roles[role].map((m) => html`<option key=${m} value=${m}>${m}</option>`)}
                </select></label>`)}
          </div>
        <//>
        <${Row} label="Tags" hint="Filter and group tasks in the list" wide>
          <div class="ts-tags">
            ${tags.map((t) => html`<span class="ts-tag" key=${t}>${t}<button title="Remove" disabled=${busy} onClick=${() => save({ remove_tags: [t] })}>×</button></span>`)}
            <input class="ts-input ts-tag-in" placeholder="+ add tag" value=${tag} disabled=${busy}
              onInput=${(e) => setTag(e.target.value)} onKeyDown=${(e) => e.key === 'Enter' && addTag()} onBlur=${addTag} />
          </div>
        <//>
      </div>
      ${err ? html`<div class="ts-err">${err}</div>` : null}
    </div>`;
}
